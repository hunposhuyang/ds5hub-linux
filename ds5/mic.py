"""DualSense microphone denoising and PipeWire virtual-sink bridge.

MicDenoise is a pure-numpy streaming spectral gate (480-sample frames at
48 kHz, 50% overlap-add, minimum-statistics noise PSD tracking) with an
optional RNNoise stage backed by the system librnnoise.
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
    host_env,
    # pactl_default_sink/list_pulse_sinks/set_pulse_default_sink are resolved
    # dynamically by MicModuleSinkCommands and act as test patch seams.
    list_pulse_sinks,
    pactl_default_sink,
    pw_cat_supports_raw,
    set_pulse_default_sink,
)
from .audio_routing import (
    AudioRouting,
    BackendSinkCommands,
    MicModuleSinkCommands,
    choose_virtual_target,
)
from .rnnoise import (
    RNNoiseDenoise,
    is_available as rnnoise_is_available,
    load_error as rnnoise_load_error,
)

DEFAULT_SINK_NAME = 'ds5-mic-dn'
CAPTURE_READ_BYTES = 480 * 4  # one 10 ms mono float32 block
STOP_JOIN_TIMEOUT = 1.5
_UNSET = object()


def _capture_int_option(value, default):
    """Return *value* when it is a positive non-bool int, else *default*."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return default
    return value


class MicDenoise:
    """Realtime spectral-gate noise reducer for mono float32 audio."""

    GATE_MIN_DB = -80.0
    GATE_MAX_DB = -10.0
    GATE_DISABLE_DB = -80.0
    GATE_HYSTERESIS_DB = 3.0
    GATE_ATTACK_MS = 5.0
    GATE_RELEASE_MS = 120.0
    GATE_HOLD_MS = 150.0
    GATE_WINDOW_MS = 10.0
    GATE_FLOOR_DB = -60.0

    def __init__(self, strength=0.5, enabled=True, highpass=True,
                 sample_rate=RATE, frame_size=480, hop_size=None,
                 threshold_db=-38.0, rnnoise=False):
        self.sample_rate = int(sample_rate)
        self.frame_size = int(frame_size)
        if self.sample_rate <= 0:
            raise ValueError('sample_rate must be positive')
        if self.frame_size < 8 or self.frame_size % 2:
            raise ValueError('frame_size must be an even number >= 8')
        self.hop_size = int(hop_size) if hop_size is not None else self.frame_size // 2
        if self.hop_size != self.frame_size // 2:
            raise ValueError('hop_size must equal frame_size // 2 (50% overlap)')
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
        self._lock = threading.RLock()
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
        self._rnnoise = None
        self._rnnoise_enabled = False
        self._reset_gate_state()
        self.set_strength(strength)
        self.set_threshold_db(threshold_db)
        self._reset_state()
        self.set_rnnoise_enabled(rnnoise)

    # -- public control ----------------------------------------------------
    def set_strength(self, strength):
        with self._lock:
            try:
                s = float(strength)
            except (TypeError, ValueError) as exc:
                raise ValueError('strength must be a finite number') from exc
            if not np.isfinite(s):
                raise ValueError('strength must be finite')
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
        with self._lock:
            return self._strength

    def set_enabled(self, enabled):
        with self._lock:
            enabled = bool(enabled)
            if enabled != self._enabled:
                self._enabled = enabled
                # The denoise path has its own streaming buffers; reset only
                # those so the loudness gate keeps its open/hold state and
                # cannot click when bypassing the denoiser.
                self._reset_denoise_state()
        return self

    @property
    def enabled(self):
        with self._lock:
            return self._enabled

    def set_threshold_db(self, threshold_db):
        with self._lock:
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
            # Changing thresholds while the gate stays enabled keeps the
            # detector history; enabling/disabling it resets for a clean start.
            if was_disabled != (not self._gate_enabled):
                self._reset_gate_state()
        return self

    @property
    def threshold_db(self):
        with self._lock:
            return self._threshold_db

    @property
    def gate_enabled(self):
        with self._lock:
            return self._gate_enabled

    def set_rnnoise_enabled(self, enabled):
        with self._lock:
            enabled = bool(enabled)
            if enabled and self._rnnoise is None:
                self._rnnoise = RNNoiseDenoise(self.sample_rate)
                self._rnnoise_enabled = True
                return self
            if enabled != self._rnnoise_enabled:
                self._rnnoise_enabled = enabled
                if self._rnnoise is not None:
                    self._rnnoise.reset()
        return self

    @property
    def rnnoise_enabled(self):
        with self._lock:
            return bool(self._rnnoise_enabled and self.rnnoise_available)

    @property
    def rnnoise_available(self):
        if self._rnnoise is not None:
            return bool(self._rnnoise.available)
        return bool(rnnoise_is_available())

    @property
    def rnnoise_error(self):
        if self._rnnoise is not None:
            return self._rnnoise.error
        return rnnoise_load_error()

    def close(self):
        """Release native resources (RNNoise state) and reset streaming buffers."""
        with self._lock:
            rn = self._rnnoise
            self._rnnoise = None
            self._rnnoise_enabled = False
            if rn is not None:
                try:
                    rn.close()
                except Exception:
                    pass
            self._reset_state()
        return self

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    # -- internal state ----------------------------------------------------
    def _reset_gate_state(self):
        self._gate_hist = np.zeros(
            self._gate_window_samples, dtype=np.float64)
        self._gate_open = False
        self._gate_gain = self._gate_floor_lin
        self._gate_hold = 0.0

    def _reset_denoise_state(self):
        self._in_prev = np.zeros(self.hop_size, dtype=np.float64)
        self._ola = np.zeros(self.frame_size, dtype=np.float64)
        self._pending = np.zeros(0, dtype=np.float32)
        self._out_queue = np.zeros(0, dtype=np.float32)
        self._prev_gain = np.ones(self._bins, dtype=np.float64)
        self._psd_smooth = None
        self._noise_low = None
        self._psd_buf = np.zeros((self._ring_len, self._bins), dtype=np.float64)
        self._psd_count = 0
        self._ring_pos = 0
        self._warmup = 0
        self._hp_z1 = 0.0
        self._hp_z2 = 0.0

    def _reset_state(self):
        self._reset_denoise_state()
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
            self._psd_buf[0] = P
            self._psd_count = 1
            self._ring_pos = 0
            self._warmup = 0
            ms_min = P
        else:
            self._psd_smooth = 0.80 * self._psd_smooth + 0.20 * P
            if self._psd_count < self._ring_len:
                self._psd_buf[self._psd_count] = self._psd_smooth
                self._psd_count += 1
            else:
                self._psd_buf[self._ring_pos] = self._psd_smooth
                self._ring_pos = (self._ring_pos + 1) % self._ring_len
            ms_min = np.min(self._psd_buf[:self._psd_count], axis=0)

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
        values = arr.tolist() if hasattr(arr, 'tolist') else list(arr)
        out = [0.0] * len(values)
        for i, xi in enumerate(values):
            yi = b0 * xi + z1
            z1 = b1 * xi - a1 * yi + z2
            z2 = b2 * xi - a2 * yi
            out[i] = yi
        self._hp_z1, self._hp_z2 = z1, z2
        return np.asarray(out, dtype=np.float32)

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
        gs = np.empty_like(g)
        gs[0] = g[0]
        gs[-1] = g[-1]
        if g.size > 2:
            gs[1:-1] = 0.25 * g[1:-1] + 0.5 * g[:-2] + 0.25 * g[2:]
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
        with self._lock:
            arr = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
            rnnoise_on = bool(
                self._rnnoise_enabled and self._rnnoise is not None
                and self._rnnoise.available)
            if self.highpass and (self._enabled or rnnoise_on):
                arr = self._apply_highpass(arr)
            if rnnoise_on:
                arr = self._rnnoise.process(arr)
            if not self._enabled:
                # Spectral denoising is bypassed but the loudness gate still
                # works on the (optionally RNNoise-cleaned) stream.
                out = self._apply_gate(arr)
                out = np.asarray(out, dtype=np.float32).copy()
                np.clip(out, -1.0, 1.0, out=out)
                return out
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
                 highpass=True, capture_backend='auto', threshold_db=-38.0,
                 enabled=True, rnnoise=False, backend=None, sink_commands=None,
                 routing=None, capture_latency_ms=20,
                 capture_process_time_ms=10, capture_policy='legacy',
                 source_pipewire=None):
        self.source = source
        self.sink_name = sink_name
        self.denoise = MicDenoise(strength=strength, enabled=enabled,
                                  highpass=highpass,
                                  threshold_db=threshold_db, rnnoise=rnnoise)
        self._denoise = self.denoise
        self.capture_backend = capture_backend
        policy = str(capture_policy or 'legacy').strip().lower()
        if policy not in ('legacy', 'auto', 'pulse', 'pipewire'):
            policy = 'legacy'
        self.capture_policy = policy
        self.source_pipewire = source_pipewire
        self.capture_latency_ms = _capture_int_option(capture_latency_ms, 20)
        self.capture_process_time_ms = min(
            _capture_int_option(capture_process_time_ms, 10),
            self.capture_latency_ms)
        self._backend = backend
        if sink_commands is not None:
            self._sink_commands = sink_commands
        elif backend is not None:
            self._sink_commands = BackendSinkCommands(backend)
        else:
            self._sink_commands = MicModuleSinkCommands()
        self._routing = (routing if routing is not None
                         else AudioRouting(clock=time.monotonic))
        self._lock = threading.RLock()
        self._start_lock = threading.Lock()
        self._starting = False
        self._deferred_stream_closes = {}
        self._stop = threading.Event()
        self._generation = 0
        self._thread = None
        self._cap = None
        self._play = None
        self._sink_node_id = None
        self._sink_handle = None
        self._sink_claim_token = None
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

    def set_strength(self, strength):
        with self._lock:
            self.denoise.set_strength(strength)
        return self

    @property
    def strength(self):
        with self._lock:
            return self.denoise.strength

    def set_denoise_enabled(self, enabled):
        with self._lock:
            self.denoise.set_enabled(enabled)
        return self

    @property
    def denoise_enabled(self):
        with self._lock:
            return self.denoise.enabled

    @property
    def gate_enabled(self):
        with self._lock:
            return self.denoise.gate_enabled

    def set_rnnoise_enabled(self, enabled):
        with self._lock:
            self.denoise.set_rnnoise_enabled(enabled)
        return self

    @property
    def rnnoise_enabled(self):
        with self._lock:
            return self.denoise.rnnoise_enabled

    @property
    def rnnoise_available(self):
        with self._lock:
            return self.denoise.rnnoise_available

    # -- process setup -----------------------------------------------------
    def _default_sink(self):
        try:
            return self._sink_commands.default_sink() or ''
        except Exception:
            return ''

    def _set_default_sink(self, name):
        try:
            return bool(self._sink_commands.set_default_sink(name))
        except Exception:
            return False

    def _list_sinks(self):
        try:
            return list(self._sink_commands.list_sinks() or [])
        except Exception:
            return []

    def _choose_default_sink_target(self, previous):
        return choose_virtual_target(
            previous, self.sink_name, self._list_sinks())

    def _set_default_sink_error(self, message):
        try:
            self._routing._set_claim_error(self.sink_name, message)
        except Exception:
            pass

    def _restore_default_sink(self, previous=None):
        """Compatibility delegate; *previous* is ignored (claim owns state)."""
        return self._routing.ensure_virtual_sink(
            self._sink_commands, self.sink_name, force=True, wait=True)

    def ensure_default_sink(self, force=False):
        """Retry restoring the default sink without blocking Engine ticks."""
        return self._routing.ensure_virtual_sink(
            self._sink_commands, self.sink_name, force=force, wait=False)

    def _capture_pwcat_cmd(self, source):
        latency_ms = self.capture_latency_ms
        pw_cmd = [
            'pw-cat', '--record', '--raw', '--format=f32',
            f'--rate={RATE}', '--channels=1']
        if latency_ms != 20:
            pw_cmd.append(f'--latency={latency_ms}ms')
        pw_cmd += [f'--target={source}', '-']
        return pw_cmd

    def _capture_parec_cmd(self, source):
        latency_ms = self.capture_latency_ms
        process_time_ms = self.capture_process_time_ms
        return [
            'parec', '--raw', '--format=float32le',
            f'--rate={RATE}', '--channels=1', f'--device={source}',
            f'--latency-msec={latency_ms}',
            f'--process-time-msec={process_time_ms}']

    def _spawn_capture(self, source, env=None):
        if self.capture_policy != 'legacy':
            return self._spawn_capture_policy(source, env=env)
        return self._spawn_capture_legacy(source, env=env)

    def _spawn_capture_legacy(self, source, env=None):
        mode = self.capture_backend
        backend_obj = self._backend
        if backend_obj is not None and mode == 'auto':
            mode = 'parec' if backend_obj.name == 'pulse' else 'pwcat'
        cmds = []
        latency_ms = self.capture_latency_ms
        process_time_ms = self.capture_process_time_ms
        pw_cmd = [
            'pw-cat', '--record', '--raw', '--format=f32',
            f'--rate={RATE}', '--channels=1']
        if latency_ms != 20:
            pw_cmd.append(f'--latency={latency_ms}ms')
        pw_cmd += [f'--target={source}', '-']
        pa_cmd = [
            'parec', '--raw', '--format=float32le',
            f'--rate={RATE}', '--channels=1', f'--device={source}',
            f'--latency-msec={latency_ms}',
            f'--process-time-msec={process_time_ms}']
        if mode == 'pwcat':
            if backend_obj is not None and backend_obj.name == 'pulse':
                raise AudioError(
                    'MicBridge: pw-cat capture is unavailable on the Pulse '
                    'audio backend')
            if not pw_cat_supports_raw():
                raise AudioError(
                    'MicBridge: pw-cat raw mode is unsupported on this '
                    'PipeWire version; use capture_backend=parec or auto')
            cmds = [('pwcat', pw_cmd), ('parec', pa_cmd)]
        elif mode == 'parec':
            # Try parec first; only probe pw-cat if parec actually fails.
            cmds = [('parec', pa_cmd), ('pwcat', pw_cmd)]
        elif pw_cat_supports_raw():
            cmds = [('pwcat', pw_cmd), ('parec', pa_cmd)]
        else:
            cmds = [('parec', pa_cmd)]
        proc_env = host_env() if env is None else env
        errors = []
        for name, cmd in cmds:
            if (backend_obj is not None and backend_obj.name == 'pulse'
                    and name == 'pwcat'):
                errors.append('pwcat: unavailable on Pulse backend')
                continue
            if name == 'pwcat' and mode == 'parec' \
                    and not pw_cat_supports_raw():
                errors.append('pwcat: raw mode unsupported by PipeWire')
                continue
            try:
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, bufsize=0, env=proc_env)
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

    def _spawn_capture_policy(self, source, env=None):
        policy = self.capture_policy
        backend_name = ''
        if self._backend is not None:
            backend_name = str(getattr(self._backend, 'name', '') or '')
        pw_source = self.source_pipewire or source
        errors = []
        proc_env = host_env() if env is None else env

        def _pwcat_candidate(target):
            if not target:
                return []
            if not pw_cat_supports_raw():
                return []
            return [('pwcat', self._capture_pwcat_cmd(target))]

        fallback_factory = None
        if policy == 'pulse':
            cmds = [('parec', self._capture_parec_cmd(source))]
        elif policy == 'pipewire':
            if not pw_cat_supports_raw():
                raise AudioError(
                    'MicBridge: pw-cat raw mode is unsupported on this '
                    'PipeWire version; use capture_backend=parec or auto')
            if not pw_source:
                raise AudioError(
                    f'MicBridge: cannot capture source {source}: '
                    'no PipeWire source')
            cmds = [('pwcat', self._capture_pwcat_cmd(pw_source))]
        elif policy == 'auto':
            if backend_name == 'pulse' and source:
                cmds = [('parec', self._capture_parec_cmd(source))]

                def fallback_factory():
                    return _pwcat_candidate(pw_source)
            elif backend_name == 'pulse':
                pw_cmds = _pwcat_candidate(pw_source)
                cmds = (pw_cmds if pw_cmds
                        else [('parec', self._capture_parec_cmd(source))])
            else:
                pw_cmds = _pwcat_candidate(pw_source)
                if pw_cmds:
                    cmds = pw_cmds

                    def fallback_factory():
                        if not source:
                            return []
                        return [('parec', self._capture_parec_cmd(source))]
                else:
                    cmds = [('parec', self._capture_parec_cmd(source))]
        else:
            cmds = [('parec', self._capture_parec_cmd(source))]

        index = 0
        fallback_used = False
        while index < len(cmds):
            name, cmd = cmds[index]
            index += 1
            try:
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, bufsize=0, env=proc_env)
            except (FileNotFoundError, OSError) as exc:
                errors.append(f'{name}: {exc}')
                proc = None
            if proc is not None:
                time.sleep(0.05)
                rc = proc.poll()
                if rc is None:
                    return proc, name
                errors.append(f'{name} exited rc={rc}')
                try:
                    proc.stdout.close()
                except Exception:
                    pass
            if index >= len(cmds) and fallback_factory is not None \
                    and not fallback_used:
                fallback_used = True
                extra = fallback_factory()
                if extra:
                    cmds.extend(extra)
        raise AudioError(
            f'MicBridge: cannot capture source {source}: {"; ".join(errors)}')

    def _spawn_playback(self, sink_name, env=None):
        cmds = [
            ['pw-cat', '--playback', '--raw', '--format=f32',
             f'--rate={RATE}', '--channels=2', f'--target={sink_name}', '-'],
            ['pacat', '--playback', '--raw', '--format=float32le',
             f'--rate={RATE}', '--channels=2', f'--device={sink_name}'],
        ]
        backend_obj = self._backend
        if backend_obj is not None:
            if backend_obj.name == 'pulse':
                cmds = cmds[1:]
        elif not pw_cat_supports_raw():
            cmds = cmds[1:]
        proc_env = host_env() if env is None else env
        errors = []
        for cmd in cmds:
            try:
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, bufsize=0, env=proc_env)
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
    def _is_start_cancelled(self, generation, stop_event):
        with self._lock:
            return (stop_event.is_set()
                    or generation != self._generation)

    def _discard_sink(self, node_id=None, handle=None):
        try:
            if handle is not None:
                handle.close()
            elif node_id is not None:
                destroy_pw_node(node_id)
        except Exception:
            pass

    def start(self):
        with self._start_lock:
            return self._start_locked()

    def _start_locked(self):
        with self._lock:
            if self._active:
                return self
            self._error = None
            self._level = 0.0
            self._in_sumsq = self._out_sumsq = 0.0
            self._in_count = self._out_count = 0
            self._starting = True
            self._generation += 1
            generation = self._generation
            stop_event = threading.Event()
            self._stop = stop_event
            source = self.source
            denoise = self.denoise
        node_id = None
        sink_handle = None
        sink_published = False
        play = None
        cap = None
        cap_backend = None
        committed = False
        claim_token = None
        try:
            if not source:
                source = find_dualsense_source()
                if not source:
                    raise AudioError(
                        'MicBridge: no DualSense microphone source found '
                        '(is the controller connected?)')
                with self._lock:
                    if (generation == self._generation
                            and not stop_event.is_set()):
                        self.source = source
            if self._is_start_cancelled(generation, stop_event):
                return self
            previous_default = self._default_sink()
            if self._is_start_cancelled(generation, stop_event):
                return self
            claim_token = self._routing.claim_virtual_sink(
                self.sink_name, previous_default)
            with self._lock:
                self._sink_claim_token = claim_token
            if self._backend is not None:
                sink_handle = self._backend.create_virtual_sink(
                    self.sink_name,
                    description='DualSense denoised microphone',
                    channels=2)
                node_id = getattr(sink_handle, 'node_id', None)
            else:
                node_id = create_null_sink(
                    self.sink_name,
                    description='DualSense denoised microphone',
                    channels=2)
            with self._lock:
                cancelled = (stop_event.is_set()
                             or generation != self._generation)
                if not cancelled:
                    if self._backend is not None:
                        self._sink_handle = sink_handle
                    else:
                        self._sink_node_id = node_id
                    sink_published = True
            if cancelled:
                return self
            try:
                # module-switch-on-connect may make the new null sink
                # the default; restore the user's previous default.
                self._routing.ensure_virtual_sink(
                    self._sink_commands, self.sink_name,
                    force=True, wait=True)
            except Exception as exc:
                self._set_default_sink_error(
                    f'恢复默认输出失败: {exc}')
            if self._is_start_cancelled(generation, stop_event):
                return self
            play = self._spawn_playback(self.sink_name)
            if self._is_start_cancelled(generation, stop_event):
                return self
            cap, cap_backend = self._spawn_capture(source)
            if self._is_start_cancelled(generation, stop_event):
                return self
            thread = threading.Thread(
                target=self._pump,
                kwargs={
                    'generation': generation,
                    'stop_event': stop_event,
                    'cap': cap,
                    'play': play,
                    'sink_node_id': node_id,
                    'sink_handle': sink_handle,
                    'claim_token': claim_token,
                    'sink_name': self.sink_name,
                },
                name='ds5-mic-bridge', daemon=True)
            with self._lock:
                if (stop_event.is_set()
                        or generation != self._generation):
                    return self
                self._denoise = denoise
                self._cap_backend = cap_backend
                thread.start()
                self._cap = cap
                self._play = play
                self._thread = thread
                self._sink_claim_token = claim_token
                self._active = True
                self._starting = False
                committed = True
                return self
        finally:
            if not committed:
                try:
                    self._teardown_processes(
                        cap=cap, play=play, generation=generation,
                        close_streams=True)
                except Exception:
                    pass
                try:
                    if sink_published:
                        self._destroy_sink(
                            node_id=node_id, handle=sink_handle,
                            generation=generation)
                    elif sink_handle is not None or node_id is not None:
                        self._discard_sink(node_id=node_id,
                                           handle=sink_handle)
                except Exception:
                    pass
                with self._lock:
                    if generation == self._generation:
                        if self._thread is not None:
                            self._thread = None
                        self._active = False
                        self._starting = False
                if claim_token is not None:
                    try:
                        self._routing.release_virtual_sink(
                            self.sink_name, claim_token)
                    except Exception:
                        pass
                with self._lock:
                    if self._sink_claim_token == claim_token:
                        self._sink_claim_token = None

    def _record_error(self, message, generation=None):
        with self._lock:
            if generation is not None and generation != self._generation:
                return
            if self._error is None:
                self._error = str(message)

    def _check_children(self, cap, play, stop_event=None, generation=None):
        if stop_event is None:
            stop_event = self._stop
        if generation is None:
            generation = self._generation
        cap_rc = cap.poll()
        if cap_rc is not None:
            if not stop_event.is_set():
                self._record_error(f'capture exited rc={cap_rc}', generation)
            return False
        play_rc = play.poll()
        if play_rc is not None:
            if not stop_event.is_set():
                self._record_error(f'playback exited rc={play_rc}', generation)
            return False
        return True

    def _pump(self, generation=None, stop_event=None, cap=None, play=None,
              sink_node_id=_UNSET, sink_handle=_UNSET, claim_token=None,
              sink_name=_UNSET):
        if generation is None:
            generation = self._generation
        if stop_event is None:
            stop_event = self._stop
        if cap is None:
            cap = self._cap
        if play is None:
            play = self._play
        if sink_node_id is _UNSET:
            sink_node_id = self._sink_node_id
        if sink_handle is _UNSET:
            sink_handle = self._sink_handle
        if sink_name is _UNSET:
            sink_name = self.sink_name
        denoise = self._denoise
        try:
            cap_fd = cap.stdout.fileno()
            os.set_blocking(cap_fd, False)
            play_fd = play.stdin.fileno()
            os.set_blocking(play_fd, False)
            in_bytes = bytearray()
            while not stop_event.is_set():
                if not self._check_children(cap, play, stop_event, generation):
                    break
                try:
                    ready, _, _ = select.select([cap_fd], [], [], 0.05)
                except (OSError, ValueError) as exc:
                    if not stop_event.is_set():
                        self._record_error(f'capture pipe error: {exc}',
                                           generation)
                    break
                if not ready:
                    continue
                if not self._check_children(cap, play, stop_event, generation):
                    break
                try:
                    chunk = os.read(cap_fd, CAPTURE_READ_BYTES)
                except BlockingIOError:
                    continue
                except OSError as exc:
                    if not stop_event.is_set():
                        self._record_error(f'capture read failed: {exc}',
                                           generation)
                    break
                if not chunk:
                    if not stop_event.is_set():
                        rc = cap.poll()
                        suffix = f' rc={rc}' if rc is not None else ''
                        self._record_error(f'capture closed{suffix}',
                                           generation)
                    break
                in_bytes.extend(chunk)
                usable = (len(in_bytes) // 4) * 4
                if usable == 0:
                    continue
                raw = bytes(in_bytes[:usable])
                del in_bytes[:usable]
                x = np.frombuffer(raw, dtype='<f4').astype(np.float32, copy=True)
                x = np.nan_to_num(x, nan=0.0, posinf=0.0, neginf=0.0)
                y = denoise.process(x)
                out_rms = float(np.sqrt(np.mean(y.astype(np.float64) ** 2))) if y.size else 0.0
                with self._lock:
                    if generation == self._generation:
                        self._in_sumsq += float(np.sum(x.astype(np.float64) ** 2))
                        self._out_sumsq += float(np.sum(y.astype(np.float64) ** 2))
                        self._in_count += int(x.size)
                        self._out_count += int(y.size)
                        self._level = 0.8 * self._level + 0.2 * out_rms
                stereo = np.repeat(y, 2).astype('<f4', copy=False)
                data = stereo.tobytes()
                try:
                    self._write_all(play_fd, data,
                                    stop_event=stop_event, play=play)
                except (BrokenPipeError, OSError) as exc:
                    if not stop_event.is_set():
                        msg = str(exc)
                        if 'playback' not in msg.lower():
                            msg = f'playback write failed: {msg}'
                        self._record_error(msg, generation)
                    break
        except Exception as exc:
            with self._lock:
                if generation == self._generation:
                    self._error = str(exc)
        finally:
            with self._lock:
                deferred = self._deferred_stream_closes.pop(
                    generation, None)
                current = generation == self._generation
                unexpected = not stop_event.is_set()
                if current:
                    self._active = False
                    if unexpected and self._error is None:
                        self._error = 'mic bridge stopped unexpectedly'
            if current and claim_token is not None:
                try:
                    self._routing.release_virtual_sink(
                        sink_name, claim_token)
                except Exception:
                    pass
            try:
                if unexpected and current:
                    try:
                        self._teardown_processes(cap=cap, play=play,
                                                 generation=generation,
                                                 close_streams=False)
                    except Exception:
                        pass
                    try:
                        self._destroy_sink(node_id=sink_node_id,
                                           handle=sink_handle,
                                           generation=generation)
                    except Exception:
                        pass
            finally:
                # Only the pump thread closes pipe file objects it used;
                # stop() either confirms the pump exited or defers the close
                # here via _deferred_stream_closes.
                if deferred is not None or (unexpected and current):
                    self._close_process_streams(cap, play)

    def _write_all(self, fd, data, stop_event=None, play=None):
        if stop_event is None:
            stop_event = self._stop
        if play is None:
            play = self._play
        try:
            os.set_blocking(fd, False)
        except (AttributeError, OSError):
            pass
        view = memoryview(data)
        while view:
            if stop_event.is_set():
                return
            if play is not None:
                rc = play.poll()
                if rc is not None:
                    raise BrokenPipeError(f'playback exited rc={rc}')
            try:
                n = os.write(fd, view)
            except InterruptedError:
                continue
            except BlockingIOError:
                try:
                    _ready, writable, _err = select.select([], [fd], [], 0.05)
                except InterruptedError:
                    continue
                except (OSError, ValueError):
                    if stop_event.is_set():
                        return
                    raise
                if not writable:
                    continue
                continue
            if n <= 0:
                raise BrokenPipeError('playback pipe closed')
            view = view[n:]

    def _terminate_processes(self, cap, play):
        for proc in (cap, play):
            if proc is None:
                continue
            try:
                if proc.poll() is None:
                    proc.terminate()
            except Exception:
                pass

    def _close_process_streams(self, cap, play):
        for proc in (cap, play):
            if proc is None:
                continue
            for name in ('stdout', 'stdin'):
                stream = getattr(proc, name, None)
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass

    def _teardown_processes(self, cap=_UNSET, play=_UNSET, generation=None,
                            close_streams=True):
        with self._lock:
            if generation is None:
                generation = self._generation
            if cap is _UNSET:
                cap = self._cap
            if play is _UNSET:
                play = self._play
        self._terminate_processes(cap, play)
        for proc in (cap, play):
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
        if close_streams:
            self._close_process_streams(cap, play)
        with self._lock:
            if generation == self._generation:
                if self._cap is cap:
                    self._cap = None
                if self._play is play:
                    self._play = None

    def _destroy_sink(self, node_id=_UNSET, generation=None, handle=_UNSET):
        with self._lock:
            if generation is None:
                generation = self._generation
            if generation != self._generation:
                return
            if handle is _UNSET:
                handle = self._sink_handle
            if handle is None:
                if node_id is _UNSET:
                    node_id = self._sink_node_id
                if node_id is None or self._sink_node_id != node_id:
                    return
                self._sink_node_id = None
            else:
                if self._sink_handle is not handle:
                    return
                self._sink_handle = None
        try:
            if handle is not None:
                handle.close()
            else:
                destroy_pw_node(node_id)
        except Exception:
            pass

    def stop(self):
        """Stop capture/playback and remove the virtual sink; never raises."""
        try:
            with self._lock:
                generation = self._generation
                stop_event = self._stop
                thread = self._thread
                cap = self._cap
                play = self._play
                sink_node_id = self._sink_node_id
                sink_handle = self._sink_handle
                claim_token = self._sink_claim_token
                try:
                    stop_event.set()
                except Exception:
                    pass
                existing_deferred = (
                    generation in self._deferred_stream_closes)
                has_streams = any(
                    getattr(proc, name, None) is not None
                    for proc in (cap, play) if proc is not None
                    for name in ('stdout', 'stdin'))
                thread_running = (
                    thread is not None
                    and (thread is threading.current_thread()
                         or thread.is_alive()))
                marker_set = False
                if (thread_running and has_streams
                        and not existing_deferred):
                    self._deferred_stream_closes[generation] = (cap, play)
                    marker_set = True
        except Exception:
            return
        # Terminate the children first so the pump thread observes EOF/exit
        # and can leave its select/read/write loop promptly.
        try:
            self._terminate_processes(cap, play)
        except Exception:
            pass
        if thread is not None and thread is not threading.current_thread():
            try:
                thread.join(timeout=STOP_JOIN_TIMEOUT)
            except Exception:
                pass
        with self._lock:
            if thread is None:
                thread_alive = False
            elif thread is threading.current_thread():
                thread_alive = True
            else:
                thread_alive = thread.is_alive()
            if thread_alive or existing_deferred:
                close_streams = False
            elif marker_set:
                if self._deferred_stream_closes.pop(generation, None) is None:
                    # The pump consumed the marker and closed its own fds.
                    close_streams = False
                else:
                    # Marker never observed by the pump; it is safe to close
                    # now because the thread is confirmed dead.
                    close_streams = True
            else:
                close_streams = True
        # Never close the pipe file objects while a pump thread that
        # outlived the join timeout may still be using their raw fds: the
        # pump closes them itself in its finally block.
        try:
            self._teardown_processes(cap=cap, play=play,
                                     generation=generation,
                                     close_streams=close_streams)
        except Exception:
            pass
        try:
            self._destroy_sink(node_id=sink_node_id, handle=sink_handle,
                               generation=generation)
        except Exception:
            pass
        if claim_token is not None:
            try:
                self._routing.release_virtual_sink(
                    self.sink_name, claim_token)
            except Exception:
                pass
        with self._lock:
            if self._sink_claim_token == claim_token:
                self._sink_claim_token = None
            close_denoise = generation == self._generation
            if close_denoise:
                if self._thread is thread:
                    self._thread = None
                self._active = False
        if close_denoise:
            try:
                self.denoise.close()
            except Exception:
                pass

    def status(self):
        try:
            default_sink_error = self._routing.mic_error(self.sink_name)
        except Exception:
            default_sink_error = None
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
                'error': self._error or default_sink_error,
                'default_sink_error': default_sink_error,
                'denoise_enabled': bool(self.denoise.enabled),
                'strength': float(self.denoise.strength),
                'gate_enabled': bool(self.denoise.gate_enabled),
                'threshold_db': float(self.denoise.threshold_db),
                'rnnoise_enabled': bool(self.denoise.rnnoise_enabled),
                'rnnoise_available': bool(self.denoise.rnnoise_available),
            }

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.stop()
        return False
