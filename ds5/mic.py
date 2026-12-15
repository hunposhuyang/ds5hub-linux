"""DualSense microphone denoising and PipeWire virtual-sink bridge.

MicDenoise is a pure-numpy streaming spectral gate (480-sample frames at
48 kHz, 50% overlap-add, minimum-statistics noise PSD tracking).
MicBridge captures the DualSense source, denoises it and feeds a runtime
PipeWire null sink so other apps can use the cleaned mic.
"""
from __future__ import annotations

import os
import select
import subprocess
import threading
import time

import numpy as np

from .audio import (
    AudioError,
    RATE,
    create_null_sink,
    destroy_pw_node,
    find_dualsense_source,
)

DEFAULT_SINK_NAME = 'ds5-mic-dn'


class MicDenoise:
    """Realtime spectral-gate noise reducer for mono float32 audio."""

    GATE_MIN_DB = -80.0
    GATE_MAX_DB = -10.0
    GATE_DISABLE_DB = -79.0
    GATE_HYSTERESIS_DB = 3.0
    GATE_ATTACK_MS = 5.0
    GATE_RELEASE_MS = 120.0
    GATE_HOLD_MS = 150.0
    GATE_WINDOW_MS = 10.0
    GATE_FLOOR_DB = -60.0

    def __init__(self, strength=0.5, enabled=True, highpass=True,
                 sample_rate=RATE, frame_size=480, hop_size=None,
                 threshold_db=-38.0):
        self.sample_rate = int(sample_rate)
        self.frame_size = int(frame_size)
        self.hop_size = int(hop_size) if hop_size is not None else self.frame_size // 2
        if self.frame_size < 8 or self.frame_size % 2:
            raise ValueError('frame_size must be an even number >= 8')
        if not (0 < self.hop_size <= self.frame_size):
            raise ValueError('hop_size must be in 1..frame_size')
        self._bins = self.frame_size // 2 + 1
        # Periodic Hann analysis/synthesis pair (sqrt-Hann); w^2 sums to 1
        # exactly with 50% overlap, giving perfect OLA reconstruction.
        n = np.arange(self.frame_size, dtype=np.float64)
        self._window = np.sqrt(0.5 - 0.5 * np.cos(2.0 * np.pi * n / self.frame_size))
        # 2nd-order Butterworth high-pass at 80 Hz (RBJ biquad, DF2T).
        fc = 80.0
        w0 = 2.0 * np.pi * fc / self.sample_rate
        cosw = np.cos(w0)
        alpha = np.sin(w0) / (2.0 * (1.0 / np.sqrt(2.0)))
        a0 = 1.0 + alpha
        b0 = (1.0 + cosw) / 2.0 / a0
        b1 = -(1.0 + cosw) / a0
        b2 = (1.0 + cosw) / 2.0 / a0
        a1 = -2.0 * cosw / a0
        a2 = (1.0 - alpha) / a0
        self._hp_b0, self._hp_b1, self._hp_b2 = b0, b1, b2
        self._hp_a1, self._hp_a2 = a1, a2
        self.highpass = bool(highpass)
        self._enabled = bool(enabled)
        self._strength = 0.5
        self._over = 2.0
        self._floor_db = -24.0
        self._floor_lin = 10.0 ** (self._floor_db / 20.0)
        self._ring_len = 100  # 1 second of 10 ms frames
        # Loudness gate setup.
        self._gate_window_samples = max(
            1, int(round(self.GATE_WINDOW_MS * 0.001 * self.sample_rate)))
        self._gate_hold_samples = self.GATE_HOLD_MS * 0.001 * self.sample_rate
        self._gate_floor_lin = 10.0 ** (self.GATE_FLOOR_DB / 20.0)
        attack_coef = np.exp(
            -1.0 / (self.GATE_ATTACK_MS * 0.001 * self.sample_rate))
        release_coef = np.exp(
            -1.0 / (self.GATE_RELEASE_MS * 0.001 * self.sample_rate))
        self._gate_attack_curve = attack_coef ** np.arange(
            1, self.hop_size + 1, dtype=np.float64)
        self._gate_release_curve = release_coef ** np.arange(
            1, self.hop_size + 1, dtype=np.float64)
        self._gate_attack_coef = float(attack_coef)
        self._gate_release_coef = float(release_coef)
        self._threshold_db = -45.0
        self._gate_enabled = False
        self._gate_open_db = -42.0
        self._gate_close_db = -48.0
        self._reset_gate_state()
        self.set_strength(strength)
        self.set_threshold_db(threshold_db)
        self._reset_state()

    # -- public control ----------------------------------------------------
    def set_strength(self, strength):
        s = float(strength)
        if s < 0.0:
            s = 0.0
        elif s > 1.0:
            s = 1.0
        self._strength = s
        self._over = 1.5 + 1.5 * s          # over-subtraction 1.5 .. 3.0
        self._floor_db = -18.0 - 12.0 * s   # soft floor -18 .. -30 dB
        self._floor_lin = 10.0 ** (self._floor_db / 20.0)
        return self

    @property
    def strength(self):
        return self._strength

    def set_enabled(self, enabled):
        enabled = bool(enabled)
        if enabled != self._enabled:
            self._enabled = enabled
            self._reset_state()
        return self

    @property
    def enabled(self):
        return self._enabled

    def set_threshold_db(self, threshold_db):
        t = float(threshold_db)
        if not np.isfinite(t):
            raise ValueError('threshold_db must be finite')
        if t < self.GATE_MIN_DB:
            t = self.GATE_MIN_DB
        elif t > self.GATE_MAX_DB:
            t = self.GATE_MAX_DB
        was_disabled = not self._gate_enabled
        self._threshold_db = t
        self._gate_enabled = t > self.GATE_DISABLE_DB
        self._gate_open_db = t + self.GATE_HYSTERESIS_DB
        self._gate_close_db = t - self.GATE_HYSTERESIS_DB
        if was_disabled != (not self._gate_enabled):
            self._reset_gate_state()
        return self

    @property
    def threshold_db(self):
        return self._threshold_db

    @property
    def gate_enabled(self):
        return self._gate_enabled

    # -- internal state ----------------------------------------------------
    def _reset_gate_state(self):
        self._gate_hist = np.zeros(
            self._gate_window_samples, dtype=np.float64)
        self._gate_open = False
        self._gate_gain = self._gate_floor_lin
        self._gate_hold = 0.0

    def _reset_state(self):
        self._in_prev = np.zeros(self.hop_size, dtype=np.float64)
        self._ola = np.zeros(self.frame_size, dtype=np.float64)
        self._pending = np.zeros(0, dtype=np.float32)
        self._out_queue = np.zeros(0, dtype=np.float32)
        self._prev_gain = np.ones(self._bins, dtype=np.float64)
        self._psd_smooth = None
        self._noise_low = None
        self._psd_ring = []
        self._ring_pos = 0
        self._warmup = 0
        self._hp_z1 = 0.0
        self._hp_z2 = 0.0
        self._reset_gate_state()

    @staticmethod
    def _median_filter(x, k=11):
        k = int(k)
        if k % 2 == 0:
            k += 1
        pad = k // 2
        padded = np.pad(np.asarray(x, dtype=np.float64), pad, mode='edge')
        windows = np.lib.stride_tricks.sliding_window_view(padded, k)
        return np.median(windows, axis=-1)

    def _update_noise(self, P):
        eps = 1e-12
        if self._noise_low is None:
            # Initial flat/persistent-peak-resistant estimate from a median
            # across neighbouring frequency bins (a narrow steady tone does
            # not inflate its own noise floor).
            self._noise_low = np.maximum(self._median_filter(P, 11), eps)
            self._psd_smooth = P.copy()
            self._psd_ring = [P.copy()]
            self._ring_pos = 0
            self._warmup = 0
            ms_min = P
        else:
            self._psd_smooth = 0.80 * self._psd_smooth + 0.20 * P
            if len(self._psd_ring) < self._ring_len:
                self._psd_ring.append(self._psd_smooth.copy())
            else:
                self._psd_ring[self._ring_pos] = self._psd_smooth.copy()
                self._ring_pos = (self._ring_pos + 1) % self._ring_len
            stack = np.stack(self._psd_ring, axis=0)
            ms_min = np.min(stack, axis=0)

            frame_power = float(np.mean(P))
            noise_power = max(float(np.mean(self._noise_low)), eps)
            # Low-energy frames update the per-bin noise PSD directly.
            # High-energy frames (e.g. a steady strong tone or speech)
            # leave the noise floor untouched.
            if frame_power < 1.8 * noise_power:
                alpha = 0.15
                self._noise_low = (1.0 - alpha) * self._noise_low + alpha * P
                self._warmup += 1
            self._noise_low = np.maximum(self._noise_low, eps)

        # Minimum statistics with bias compensation; taking the minimum of
        # the low-energy tracker and the MS estimate keeps both fast
        # adaptation and resistance to non-stationary bursts.
        noise_est = np.minimum(self._noise_low, ms_min * 2.2)
        return np.maximum(noise_est, eps)

    def _apply_highpass(self, arr):
        b0, b1, b2 = self._hp_b0, self._hp_b1, self._hp_b2
        a1, a2 = self._hp_a1, self._hp_a2
        z1, z2 = self._hp_z1, self._hp_z2
        out = np.empty(arr.size, dtype=np.float32)
        for i in range(arr.size):
            xi = float(arr[i])
            yi = b0 * xi + z1
            z1 = b1 * xi - a1 * yi + z2
            z2 = b2 * xi - a2 * yi
            out[i] = yi
        self._hp_z1, self._hp_z2 = z1, z2
        return out

    def _process_frame(self, frame):
        windowed = frame * self._window
        X = np.fft.rfft(windowed)
        P = X.real * X.real + X.imag * X.imag
        noise_est = self._update_noise(P)

        eps = 1e-12 * max(float(np.max(P)), 1.0)
        gain = 1.0 - self._over * noise_est / (P + eps)
        np.clip(gain, self._floor_lin, 1.0, out=gain)

        # Light frequency smoothing.
        g = gain
        gs = 0.25 * g + 0.5 * np.roll(g, 1) + 0.25 * np.roll(g, -1)
        gs[0] = g[0]
        gs[-1] = g[-1]
        # Temporal smoothing.
        gain = 0.6 * self._prev_gain + 0.4 * gs
        np.clip(gain, self._floor_lin, 1.0, out=gain)
        self._prev_gain = gain

        Y = X * gain
        y = np.fft.irfft(Y, n=self.frame_size) * self._window
        return y

    def _apply_gate(self, block):
        if not self._gate_enabled:
            return block
        x = np.asarray(block, dtype=np.float64)
        n = x.size
        if n == 0:
            return block
        # Short-time RMS over a ~10 ms sliding window (pre-gate so that
        # muting cannot latch the detector closed).
        hist = np.concatenate((self._gate_hist, x))
        if hist.size > self._gate_window_samples:
            hist = hist[-self._gate_window_samples:]
        self._gate_hist = hist
        rms = float(np.sqrt(np.mean(hist * hist)))
        level_db = 20.0 * np.log10(rms + 1e-12)

        if self._gate_open:
            if level_db <= self._gate_close_db:
                self._gate_hold += n
                if self._gate_hold >= self._gate_hold_samples:
                    self._gate_open = False
            else:
                self._gate_hold = 0.0
        else:
            if level_db >= self._gate_open_db:
                self._gate_open = True
                self._gate_hold = 0.0

        target = 1.0 if self._gate_open else self._gate_floor_lin
        g0 = self._gate_gain
        if target == 1.0:
            if n == self._gate_attack_curve.size:
                curve = self._gate_attack_curve
            else:
                curve = self._gate_attack_coef ** np.arange(
                    1, n + 1, dtype=np.float64)
        else:
            if n == self._gate_release_curve.size:
                curve = self._gate_release_curve
            else:
                curve = self._gate_release_coef ** np.arange(
                    1, n + 1, dtype=np.float64)
        gains = target + (g0 - target) * curve
        self._gate_gain = float(gains[-1])
        return (x * gains).astype(np.float32)

    def process(self, block):
        arr = np.asarray(block, dtype=np.float32)
        if arr.ndim == 2 and arr.shape[1] == 1:
            arr = arr[:, 0]
        if arr.ndim != 1:
            raise ValueError(f'MicDenoise expects mono audio, got shape {arr.shape}')
        if arr.size == 0:
            return arr.copy()
        if not self._enabled:
            return arr.copy()
        arr = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
        if self.highpass:
            arr = self._apply_highpass(arr)
        n_in = arr.size

        if self._pending.size:
            self._pending = np.concatenate((self._pending, arr))
        else:
            self._pending = arr.copy()

        out_chunks = []
        while self._pending.size >= self.hop_size:
            new_hop = self._pending[:self.hop_size]
            self._pending = self._pending[self.hop_size:]
            frame = np.concatenate((self._in_prev, new_hop))
            self._in_prev = new_hop.astype(np.float64)
            y = self._process_frame(frame.astype(np.float64))
            self._ola += y
            hop_out = self._ola[:self.hop_size].astype(np.float32).copy()
            out_chunks.append(self._apply_gate(hop_out))
            self._ola[:-self.hop_size] = self._ola[self.hop_size:]
            self._ola[-self.hop_size:] = 0.0

        if out_chunks:
            new_out = np.concatenate(out_chunks)
            if self._out_queue.size:
                self._out_queue = np.concatenate((self._out_queue, new_out))
            else:
                self._out_queue = new_out

        if self._out_queue.size >= n_in:
            out = self._out_queue[:n_in].copy()
            self._out_queue = self._out_queue[n_in:]
        else:
            out = np.zeros(n_in, dtype=np.float32)
            k = self._out_queue.size
            if k:
                out[:k] = self._out_queue
            self._out_queue = np.zeros(0, dtype=np.float32)
        out = np.nan_to_num(out, nan=0.0, posinf=0.0, neginf=0.0)
        np.clip(out, -1.0, 1.0, out=out)
        return out


class MicBridge:
    """Capture DualSense mic -> denoise -> runtime PipeWire virtual sink."""

    def __init__(self, source=None, sink_name=DEFAULT_SINK_NAME, strength=0.5,
                 highpass=True, capture_backend='auto', threshold_db=-38.0):
        self.source = source
        self.sink_name = sink_name
        self.denoise = MicDenoise(strength=strength, highpass=highpass,
                                  threshold_db=threshold_db)
        self.capture_backend = capture_backend
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._cap = None
        self._play = None
        self._sink_node_id = None
        self._active = False
        self._level = 0.0
        self._in_sumsq = 0.0
        self._out_sumsq = 0.0
        self._in_count = 0
        self._out_count = 0
        self._error = None

    def set_threshold_db(self, threshold_db):
        with self._lock:
            self.denoise.set_threshold_db(threshold_db)
        return self

    @property
    def threshold_db(self):
        with self._lock:
            return self.denoise.threshold_db

    # -- process setup -----------------------------------------------------
    def _spawn_capture(self, source):
        backend = self.capture_backend
        cmds = []
        pw_cmd = [
            'pw-cat', '--record', '--raw', '--format=f32',
            f'--rate={RATE}', '--channels=1', f'--target={source}', '-']
        pa_cmd = [
            'parec', '--raw', '--format=float32le',
            f'--rate={RATE}', '--channels=1', f'--device={source}',
            '--latency-msec=20', '--process-time-msec=10']
        if backend == 'parec':
            cmds = [('parec', pa_cmd), ('pwcat', pw_cmd)]
        elif backend == 'pwcat':
            cmds = [('pwcat', pw_cmd), ('parec', pa_cmd)]
        else:
            cmds = [('pwcat', pw_cmd), ('parec', pa_cmd)]
        errors = []
        for name, cmd in cmds:
            try:
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, bufsize=0)
            except (FileNotFoundError, OSError) as exc:
                errors.append(f'{name}: {exc}')
                continue
            time.sleep(0.05)
            rc = proc.poll()
            if rc is None:
                return proc, name
            errors.append(f'{name} exited rc={rc}')
            try:
                proc.stdout.close()
            except Exception:
                pass
        raise AudioError(
            f'MicBridge: cannot capture source {source}: {"; ".join(errors)}')

    def _spawn_playback(self, sink_name):
        cmds = [
            ['pw-cat', '--playback', '--raw', '--format=f32',
             f'--rate={RATE}', '--channels=2', f'--target={sink_name}', '-'],
            ['pacat', '--playback', '--raw', '--format=float32le',
             f'--rate={RATE}', '--channels=2', f'--device={sink_name}'],
        ]
        errors = []
        for cmd in cmds:
            try:
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, bufsize=0)
            except (FileNotFoundError, OSError) as exc:
                errors.append(f'{cmd[0]}: {exc}')
                continue
            time.sleep(0.05)
            rc = proc.poll()
            if rc is None:
                return proc
            errors.append(f'{cmd[0]} exited rc={rc}')
            try:
                proc.stdin.close()
            except Exception:
                pass
        raise AudioError(
            f'MicBridge: cannot play to virtual sink {sink_name}: '
            f'{"; ".join(errors)}')

    # -- lifecycle ---------------------------------------------------------
    def start(self):
        with self._lock:
            if self._active:
                return self
            self._stop.clear()
            self._error = None
            self._level = 0.0
            self._in_sumsq = self._out_sumsq = 0.0
            self._in_count = self._out_count = 0
            source = self.source or find_dualsense_source()
            if not source:
                raise AudioError(
                    'MicBridge: no DualSense microphone source found '
                    '(is the controller connected?)')
            self.source = source
            try:
                node_id = create_null_sink(
                    self.sink_name,
                    description='DualSense denoised microphone',
                    channels=2)
                self._sink_node_id = node_id
                play = self._spawn_playback(self.sink_name)
                self._play = play
                cap, backend = self._spawn_capture(source)
                self._cap = cap
                self._cap_backend = backend
                self._denoise = self.denoise
                self._thread = threading.Thread(
                    target=self._pump, name='ds5-mic-bridge', daemon=True)
                self._active = True
                self._thread.start()
            except Exception:
                self._teardown_processes()
                self._destroy_sink()
                self._active = False
                raise
            return self

    def _pump(self):
        cap = self._cap
        play = self._play
        try:
            cap_fd = cap.stdout.fileno()
            os.set_blocking(cap_fd, False)
            in_bytes = bytearray()
            while not self._stop.is_set():
                try:
                    ready, _, _ = select.select([cap_fd], [], [], 0.05)
                except (OSError, ValueError):
                    break
                if not ready:
                    if cap.poll() is not None:
                        break
                    continue
                try:
                    chunk = os.read(cap_fd, 4096)
                except BlockingIOError:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                in_bytes.extend(chunk)
                usable = (len(in_bytes) // 4) * 4
                if usable == 0:
                    continue
                raw = bytes(in_bytes[:usable])
                del in_bytes[:usable]
                x = np.frombuffer(raw, dtype='<f4').astype(np.float32, copy=True)
                x = np.nan_to_num(x, nan=0.0, posinf=0.0, neginf=0.0)
                y = self._denoise.process(x)
                in_rms = float(np.sqrt(np.mean(x.astype(np.float64) ** 2))) if x.size else 0.0
                out_rms = float(np.sqrt(np.mean(y.astype(np.float64) ** 2))) if y.size else 0.0
                with self._lock:
                    self._in_sumsq += float(np.sum(x.astype(np.float64) ** 2))
                    self._out_sumsq += float(np.sum(y.astype(np.float64) ** 2))
                    self._in_count += int(x.size)
                    self._out_count += int(y.size)
                    self._level = 0.8 * self._level + 0.2 * out_rms
                stereo = np.repeat(y, 2).astype('<f4', copy=False)
                data = stereo.tobytes()
                try:
                    self._write_all(play.stdin.fileno(), data)
                except (BrokenPipeError, OSError):
                    break
        except Exception as exc:
            with self._lock:
                self._error = str(exc)
        finally:
            with self._lock:
                self._active = False

    def _write_all(self, fd, data):
        view = memoryview(data)
        while view:
            if self._stop.is_set():
                return
            try:
                n = os.write(fd, view)
            except BlockingIOError:
                select.select([], [fd], [], 0.05)
                continue
            if n <= 0:
                raise BrokenPipeError('playback pipe closed')
            view = view[n:]

    def _teardown_processes(self):
        for proc in (self._cap, self._play):
            if proc is None:
                continue
            try:
                if proc.poll() is None:
                    proc.terminate()
            except Exception:
                pass
        for proc in (self._cap, self._play):
            if proc is None:
                continue
            try:
                proc.wait(timeout=0.5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=0.5)
                except Exception:
                    pass
            for stream in (proc.stdout, proc.stdin):
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass
        self._cap = None
        self._play = None

    def _destroy_sink(self):
        node_id = self._sink_node_id
        self._sink_node_id = None
        if node_id is not None:
            try:
                destroy_pw_node(node_id)
            except Exception:
                pass

    def stop(self):
        """Stop capture/playback and remove the virtual sink; never raises."""
        try:
            self._stop.set()
        except Exception:
            pass
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            try:
                thread.join(timeout=1.5)
            except Exception:
                pass
        self._thread = None
        try:
            self._teardown_processes()
        except Exception:
            pass
        self._destroy_sink()
        with self._lock:
            self._active = False

    def status(self):
        with self._lock:
            in_rms = (float(np.sqrt(self._in_sumsq / self._in_count))
                      if self._in_count else 0.0)
            out_rms = (float(np.sqrt(self._out_sumsq / self._out_count))
                       if self._out_count else 0.0)
            return {
                'active': bool(self._active),
                'source': self.source,
                'sink': self.sink_name,
                'level': float(self._level),
                'input_rms': in_rms,
                'output_rms': out_rms,
                'error': self._error,
            }

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.stop()
        return False
