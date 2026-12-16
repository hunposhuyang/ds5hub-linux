"""Unit tests for ds5.audio and ds5.mic.

Run from the repository root with:
    .venv/bin/python -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
import uuid
from unittest import mock

import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import audio  # noqa: E402
from ds5 import mic  # noqa: E402
from ds5.audio import AlsaOut, AudioError, MonitorTap, float32_to_s16  # noqa: E402
from ds5.mic import MicBridge, MicDenoise  # noqa: E402


def _live_card():
    try:
        return audio.find_dualsense_card(prefer_bus='usb')
    except AudioError:
        return None


def _pactl_available():
    if not shutil.which('pactl'):
        return False
    rc, _, _ = audio._run_cmd(['pactl', 'info'], timeout=2.0)
    return rc == 0


LIVE_CARD = _live_card()
PACTL_AVAILABLE = _pactl_available()


def _estimate_snr(sig, freq, sr=48000):
    """Estimate narrowband tone SNR (middle section) by least-squares fit."""
    sig = np.asarray(sig, dtype=np.float64)
    sig = sig[len(sig) // 6: -len(sig) // 6]
    t = np.arange(len(sig)) / sr
    c = np.cos(2.0 * np.pi * freq * t)
    s = np.sin(2.0 * np.pi * freq * t)
    a = 2.0 * np.mean(sig * c)
    b = 2.0 * np.mean(sig * s)
    tone_power = (a * a + b * b) / 2.0
    residual = sig - (a * c + b * s)
    noise_power = float(np.mean(residual ** 2))
    return 10.0 * np.log10(tone_power / (noise_power + 1e-15))


class MicDenoiseTests(unittest.TestCase):
    def test_snr_improves_and_no_nan(self):
        sr = 48000
        t = np.arange(sr * 2, dtype=np.float64) / sr
        rng = np.random.default_rng(1234)
        noise = rng.normal(0.0, 0.05, len(t))
        tone = 0.25 * np.sin(2.0 * np.pi * 1000.0 * t)
        x = (noise + tone).astype(np.float32)

        dn = MicDenoise(strength=0.5)
        # Feed irregular blocks to exercise streaming/OLA buffering.
        blocks = []
        i = 0
        sizes = [100, 333, 480, 128, 777, 240, 512]
        k = 0
        while i < len(x):
            n = sizes[k % len(sizes)]
            blocks.append(dn.process(x[i:i + n]))
            i += n
            k += 1
        y = np.concatenate(blocks)
        self.assertEqual(len(y), len(x))
        self.assertTrue(np.all(np.isfinite(y)))
        snr_in = _estimate_snr(x, 1000.0)
        snr_out = _estimate_snr(y, 1000.0)
        self.assertGreater(snr_out, snr_in + 3.0,
                           f'SNR did not improve: {snr_in:.1f} -> {snr_out:.1f} dB')

    def test_noise_only_reduces_rms(self):
        sr = 48000
        rng = np.random.default_rng(7)
        x = rng.normal(0.0, 0.1, sr * 2).astype(np.float32)
        dn = MicDenoise(strength=0.5)
        y = np.concatenate([dn.process(x[i:i + 480]) for i in range(0, len(x), 480)])
        rms_in = float(np.sqrt(np.mean(x.astype(np.float64) ** 2)))
        rms_out = float(np.sqrt(np.mean(y.astype(np.float64) ** 2)))
        self.assertTrue(np.all(np.isfinite(y)))
        self.assertLess(rms_out, rms_in * 0.7)

    def test_bypass_and_control(self):
        rng = np.random.default_rng(3)
        x = rng.normal(0.0, 0.1, 1000).astype(np.float32)
        dn = MicDenoise(threshold_db=-80.0)
        dn.set_enabled(False)
        y = dn.process(x)
        np.testing.assert_array_equal(y, x)
        dn.set_enabled(True)
        self.assertIs(dn.set_strength(0.0), dn)
        self.assertIs(dn.set_strength(5.0), dn)
        self.assertEqual(dn.strength, 1.0)
        dn.set_strength(-1.0)
        self.assertEqual(dn.strength, 0.0)
        # Strength changes attenuation floor range.
        floors = []
        for s in (0.0, 1.0):
            d = MicDenoise(strength=s)
            floors.append(d._floor_db)
        self.assertAlmostEqual(floors[0], -18.0)
        self.assertAlmostEqual(floors[1], -30.0)

    def test_highpass_removes_dc(self):
        sr = 48000
        x = np.full(sr, 0.5, dtype=np.float32)
        dn = MicDenoise(highpass=True)
        y = np.concatenate([dn.process(x[i:i + 480]) for i in range(0, len(x), 480)])
        self.assertTrue(np.all(np.isfinite(y)))
        # Ignore start-up transient.
        tail = y[len(y) // 2:]
        self.assertLess(float(np.sqrt(np.mean(tail.astype(np.float64) ** 2))), 0.05)

    def test_empty_block(self):
        dn = MicDenoise()
        y = dn.process(np.zeros(0, dtype=np.float32))
        self.assertEqual(y.shape, (0,))


class AlsaOutFormattingTests(unittest.TestCase):
    def test_float_to_s16_clip_and_convert(self):
        frames = np.array([
            [-2.0, -1.0, -0.5, 0.0],
            [0.5, 1.0, 2.0, np.nan],
        ], dtype=np.float32)
        out = float32_to_s16(frames)
        self.assertEqual(out.dtype, np.int16)
        self.assertEqual(out.shape, (2, 4))
        np.testing.assert_array_equal(
            out[0], np.array([-32768, -32768, -16384, 0], dtype=np.int16))
        np.testing.assert_array_equal(
            out[1], np.array([16384, 32767, 32767, 0], dtype=np.int16))

    def test_float_to_s16_shape_validation(self):
        with self.assertRaises(ValueError):
            float32_to_s16(np.zeros((10, 2), dtype=np.float32))
        with self.assertRaises(ValueError):
            float32_to_s16(np.zeros(10, dtype=np.float32))

    def test_write_interleaved_handles_partial_writes_and_recover(self):
        class FakeLib:
            def __init__(self):
                self.returns = [2, -32, 3]
                self.write_calls = []
                self.recover_calls = []

            def snd_pcm_writei(self, pcm, ptr, frames):
                self.write_calls.append(int(frames))
                if self.returns:
                    return self.returns.pop(0)
                return int(frames)

            def snd_pcm_recover(self, pcm, err, silent):
                self.recover_calls.append(int(err))
                return 0

        out = AlsaOut(card=99)
        fake = FakeLib()
        out._lib = fake
        out._pcm = object()  # mark as open for mock test
        frames = np.arange(20, dtype=np.int16).reshape(5, 4)
        out.write_interleaved(frames)
        self.assertEqual(fake.write_calls, [5, 3, 3])
        self.assertEqual(fake.recover_calls, [-32])

    def test_write_floats_uses_formatting(self):
        out = AlsaOut(card=99)
        captured = {}

        def fake_write(arr):
            captured['arr'] = arr.copy()

        out._write_all = fake_write
        floats = np.array([[0.0, 0.0, 0.0, 0.0],
                           [0.5, -0.5, 1.0, -2.0]], dtype=np.float32)
        out.write_floats(floats)
        arr = captured['arr']
        self.assertEqual(arr.dtype, np.int16)
        self.assertEqual(arr.shape, (2, 4))
        np.testing.assert_array_equal(
            arr[1], np.array([16384, -16384, 32767, -32768], dtype=np.int16))

    def test_busy_open_error_is_informative(self):
        class BusyLib:
            def snd_pcm_open(self, pcm, name, stream, mode):
                return -16

            def snd_strerror(self, code):
                return b'Device or resource busy'

            def snd_pcm_close(self, pcm):
                return 0

        out = AlsaOut(card=7)
        with mock.patch.object(audio, '_ALSA_LIB', BusyLib()):
            with self.assertRaises(AudioError) as cm:
                out.open()
        msg = str(cm.exception).lower()
        self.assertIn('busy', msg)
        self.assertIn('hw:7,0', msg)
        self.assertIsNone(out._pcm)


class MonitorTapTests(unittest.TestCase):
    def test_parsing_fake_pipe(self):
        rfd, wfd = os.pipe()
        read_file = os.fdopen(rfd, 'rb', buffering=0)
        frames = np.arange(1, 9, dtype='<f4').reshape(4, 2)
        data = frames.tobytes()
        os.write(wfd, data)

        class FakeProc:
            def __init__(self):
                self.stdout = read_file
                self.returncode = None

            def poll(self):
                return None

            def terminate(self):
                self.returncode = 0

            def kill(self):
                self.returncode = -9

            def wait(self, timeout=None):
                return 0

        proc = FakeProc()
        tap = MonitorTap(source='fake.monitor')
        with mock.patch.object(audio.subprocess, 'Popen', return_value=proc):
            tap.start()
            try:
                first = tap.read(2, timeout=0.5)
                self.assertEqual(first.shape, (2, 2))
                np.testing.assert_allclose(first, frames[:2])
                second = tap.read(2, timeout=0.5)
                np.testing.assert_allclose(second, frames[2:4])
                # Timeout returns exact shape, zero-padded.
                third = tap.read(3, timeout=0.05)
                self.assertEqual(third.shape, (3, 2))
                self.assertEqual(third.dtype, np.float32)
                np.testing.assert_array_equal(third, np.zeros((3, 2), dtype=np.float32))
            finally:
                tap.close()
                os.close(wfd)
                try:
                    read_file.close()
                except Exception:
                    pass

    def test_read_without_start_raises(self):
        tap = MonitorTap(source='fake.monitor')
        with self.assertRaises(AudioError):
            tap.read(10, 0.01)


class DiscoveryTests(unittest.TestCase):
    def test_card_absent_raises_clear_error(self):
        with tempfile.TemporaryDirectory() as d:
            empty_sys = os.path.join(d, 'sound')
            os.makedirs(empty_sys)
            cards_file = os.path.join(d, 'cards')
            with open(cards_file, 'w') as f:
                f.write(' 0 [HDMI           ]: HDA-Intel - HDA ATI HDMI\n'
                        '                      HDA ATI HDMI at 0xdfb20000 irq 130\n')
            old_sys, old_cards = audio.SYS_SOUND, audio.PROC_ASOUND_CARDS
            audio.SYS_SOUND = empty_sys
            audio.PROC_ASOUND_CARDS = cards_file
            try:
                self.assertEqual(audio.list_dualsense_cards(), [])
                with self.assertRaises(AudioError) as cm:
                    audio.find_dualsense_card()
                self.assertIn('No DualSense ALSA card', str(cm.exception))
            finally:
                audio.SYS_SOUND, audio.PROC_ASOUND_CARDS = old_sys, old_cards

    def test_fake_sysfs_card_and_preference(self):
        with tempfile.TemporaryDirectory() as d:
            sys_root = os.path.join(d, 'sound')
            os.makedirs(sys_root)
            for idx, product in ((4, '0ce6'), (6, '0df2')):
                card_dir = os.path.join(sys_root, f'card{idx}')
                dev_dir = os.path.join(card_dir, 'device')
                os.makedirs(dev_dir)
                with open(os.path.join(card_dir, 'id'), 'w') as f:
                    f.write('Controller\n')
                with open(os.path.join(dev_dir, 'idVendor'), 'w') as f:
                    f.write('054c\n')
                with open(os.path.join(dev_dir, 'idProduct'), 'w') as f:
                    f.write(product + '\n')
            cards_file = os.path.join(d, 'cards')
            with open(cards_file, 'w') as f:
                f.write(' 4 [Controller     ]: USB-Audio - DualSense Wireless Controller\n'
                        '                      Sony DualSense Wireless Controller at usb-0000:00:1\n'
                        ' 6 [Controller     ]: USB-Audio - DualSense Edge Wireless Controller\n'
                        '                      Sony DualSense Edge Wireless Controller at usb-0000:00:2\n')
            old_sys, old_cards = audio.SYS_SOUND, audio.PROC_ASOUND_CARDS
            audio.SYS_SOUND = sys_root
            audio.PROC_ASOUND_CARDS = cards_file
            try:
                cards = audio.list_dualsense_cards()
                self.assertEqual([c['index'] for c in cards], [4, 6])
                self.assertEqual(audio.find_dualsense_card(prefer_bus='usb'), 4)
                self.assertEqual(
                    audio.find_dualsense_card(predicate=lambda c: c['is_edge']), 6)
                self.assertEqual(
                    audio.find_dualsense_card(prefer_name='edge'), 6)
            finally:
                audio.SYS_SOUND, audio.PROC_ASOUND_CARDS = old_sys, old_cards

    def test_list_endpoints_filters_dualsense(self):
        cards = [{
            'index': 10,
            'name': 'alsa_card.usb-Sony_DualSense-00',
            'description': 'DualSense wireless controller',
            'properties': {'device.description': 'DualSense'},
        }, {
            'index': 11,
            'name': 'alsa_card.pci-0000_00_1f.3',
            'description': 'Built-in Audio',
            'properties': {},
        }]
        sinks = [{
            'index': 20,
            'name': 'alsa_output.usb-Sony_DualSense-00.sink',
            'description': 'DualSense sink',
            'properties': {},
        }]
        sources = [{
            'index': 21,
            'name': 'alsa_input.usb-Sony_DualSense-00.source',
            'description': 'DualSense mic',
            'properties': {},
        }, {
            'index': 22,
            'name': 'alsa_output.usb-Sony_DualSense-00.sink.monitor',
            'description': 'DualSense monitor',
            'properties': {'device.class': 'monitor'},
        }]

        def fake_run(cmd, timeout=3.0, **kwargs):
            if 'cards' in cmd:
                return 0, json.dumps(cards), ''
            if 'sinks' in cmd:
                return 0, json.dumps(sinks), ''
            if 'sources' in cmd:
                return 0, json.dumps(sources), ''
            return 1, '', 'unexpected'

        with mock.patch.object(audio, '_run_cmd', side_effect=fake_run):
            eps = audio.list_dualsense_endpoints()
        self.assertEqual([c['name'] for c in eps['cards']],
                         ['alsa_card.usb-Sony_DualSense-00'])
        self.assertEqual(eps['sinks'][0]['monitor'],
                         'alsa_output.usb-Sony_DualSense-00.sink.monitor')
        self.assertEqual(len(eps['sources']), 2)
        self.assertTrue(eps['sources'][1]['is_monitor'])


class NullSinkHelperTests(unittest.TestCase):
    def test_create_null_sink_replaces_stale_and_returns_node_id(self):
        with mock.patch.object(audio, 'pw_node_id_by_name',
                               side_effect=[55, 77]) as find, \
                mock.patch.object(audio, 'destroy_pw_node') as destroy, \
                mock.patch.object(
                    audio.subprocess, 'run',
                    return_value=mock.Mock(returncode=0, stdout='',
                                           stderr='')), \
                mock.patch.object(
                    audio, '_run_cmd',
                    return_value=(0, '1\tds5-test\tsink\n', '')):
            node_id = audio.create_null_sink('ds5-test', description='desc',
                                             channels=2, timeout=0.5)
        self.assertEqual(node_id, 77)
        destroy.assert_called_once_with(55, timeout=0.5)
        self.assertEqual(find.call_args_list[0],
                         mock.call('ds5-test', timeout=0.5))

    def test_create_null_sink_failure_destroys_created_node(self):
        calls = []

        def lookup(name, timeout=3.0):
            calls.append(name)
            return None if len(calls) == 1 else 66

        with mock.patch.object(audio, 'pw_node_id_by_name',
                               side_effect=lookup), \
                mock.patch.object(audio, 'destroy_pw_node') as destroy, \
                mock.patch.object(
                    audio.subprocess, 'run',
                    return_value=mock.Mock(returncode=0, stdout='',
                                           stderr='')), \
                mock.patch.object(audio, '_run_cmd', return_value=(0, '', '')):
            with self.assertRaises(AudioError):
                audio.create_null_sink('ds5-test', timeout=0.05)
        destroy.assert_called_once_with(66, timeout=0.05)


class MicBridgeDegradeTests(unittest.TestCase):
    def test_start_raises_without_source_and_stop_is_safe(self):
        b = MicBridge(source=None)
        with mock.patch.object(mic, 'find_dualsense_source', return_value=None):
            with self.assertRaises(AudioError):
                b.start()
        b.stop()
        b.stop()
        st = b.status()
        self.assertFalse(st['active'])
        self.assertIn('source', st)
        self.assertIn('sink', st)
        self.assertIn('level', st)


class MicBridgeCleanupTests(unittest.TestCase):
    def test_stop_destroys_owned_sink_and_is_idempotent(self):
        b = MicBridge(source='fake')
        b._sink_node_id = 4242
        with mock.patch.object(mic, 'destroy_pw_node') as destroy:
            b.stop()
            b.stop()
        destroy.assert_called_once_with(4242)
        self.assertIsNone(b._sink_node_id)

    def test_pump_unexpected_exit_destroys_sink_and_processes(self):
        import threading
        b = MicBridge(source='fake')
        b._sink_node_id = 77
        rfd, wfd = os.pipe()
        os.close(wfd)
        read_file = os.fdopen(rfd, 'rb', buffering=0)

        class FakeProc:
            def __init__(self, stdout=None):
                self.stdout = stdout
                self.stdin = None
                self.returncode = None
                self.terminated = False

            def poll(self):
                return self.returncode

            def terminate(self):
                self.terminated = True
                self.returncode = 0

            def kill(self):
                self.returncode = -9

            def wait(self, timeout=None):
                return self.returncode or 0

        cap = FakeProc(stdout=read_file)
        play = FakeProc()
        b._cap = cap
        b._play = play
        b._denoise = b.denoise
        b._thread = threading.current_thread()
        with mock.patch.object(mic, 'destroy_pw_node') as destroy:
            b._pump()
        destroy.assert_called_once_with(77)
        self.assertIsNone(b._sink_node_id)
        self.assertIsNone(b._cap)
        self.assertIsNone(b._play)
        self.assertFalse(b._active)
        try:
            read_file.close()
        except Exception:
            pass


@unittest.skipUnless(LIVE_CARD is not None, 'DualSense ALSA card not connected')
class LiveAlsaTests(unittest.TestCase):
    def test_silent_buffer_write(self):
        out = AlsaOut(card=LIVE_CARD)
        try:
            out.open()
        except AudioError as exc:
            if 'busy' in str(exc).lower() or 'code -16' in str(exc):
                self.skipTest(f'ALSA card busy: {exc}')
            raise
        try:
            frames = np.zeros((960, 4), dtype=np.int16)
            out.write_interleaved(frames)
            out.write_floats(np.zeros((240, 4), dtype=np.float32))
        finally:
            out.close()


@unittest.skipUnless(PACTL_AVAILABLE and shutil.which('pw-cli'),
                     'PipeWire runtime tools not available')
class VirtualSinkTests(unittest.TestCase):
    def test_create_null_sink_and_cleanup(self):
        name = f'ds5-mic-dn-test-{os.getpid()}-{uuid.uuid4().hex[:8]}'
        node_id = None
        try:
            node_id = audio.create_null_sink(name, channels=2)
            rc, out, _ = audio._run_cmd(['pactl', 'list', 'short', 'sources'])
            self.assertEqual(rc, 0)
            self.assertIn(name + '.monitor', out)
        finally:
            if node_id is not None:
                audio.destroy_pw_node(node_id)
            leftover = audio.pw_node_id_by_name(name)
            if leftover is not None:
                audio.destroy_pw_node(leftover)
        deadline = time.monotonic() + 2.0
        out = ''
        rc = 0
        while time.monotonic() < deadline:
            rc, out, _ = audio._run_cmd(['pactl', 'list', 'short', 'sources'])
            if rc != 0 or name + '.monitor' not in out:
                break
            time.sleep(0.02)
        if rc == 0:
            self.assertNotIn(name + '.monitor', out)
        self.assertIsNone(audio.pw_node_id_by_name(name))


if __name__ == '__main__':
    unittest.main()
