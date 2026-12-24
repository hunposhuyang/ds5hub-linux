"""Audio -> haptics DSP.

Per side (left/right game audio):
  STFT (1024, hop 10 ms) -> impact / sustain separation: a per-bin "sustain floor" follows slowly
  rising, quickly falling energy (music, ambience, voices); a frequency-median gives the
  broadband part. Only energy that is broadband AND above the floor counts as an impact.
  Onset detector (spectral flux 1.5-11 kHz) adds a short accent to sharp attacks.
  Analysis bands (profile-configurable, 1-8 bands; the default preset uses three) ->
  envelopes -> one carrier per band, sized for the hand and the voice coils.  Default:
    body 65 Hz   (weight; low enough to feel heavy, high enough not to buzz)
    mid 115 Hz   (punch; the DualSense coils are most efficient around here)
    edge 165 Hz  (crisp but not shrill: clashes, clicks, footsteps)
  The right coil plays with an inverted carrier so both hands do not feel one centred buzz.
  Auto level: 8 s history, 97.5th percentile, steered to -14 dBFS.
"""
# Derived from PS5Haptics haptic_dsp.py:
# https://github.com/QINYAN123/PS5Haptics
# Copyright (c) 2026 轻言black (GitHub: QINYAN123)
# Licensed under the MIT License; see LICENSES/PS5Haptics-MIT.txt.
# Modifications for DS5Hub Linux copyright (c) 2026 hunposhuyang (MIT).
import collections
import math
import numpy as np

from .haptic_profiles import BASE_GRIP_PROFILE, RATE, validate_profile

HOP = 480            # 10 ms hop
NFFT = 1024
BIN_HZ = RATE / NFFT


def _median_filter_nearest(values, size):
    """1-D sliding median with edge replication (odd window size)."""
    arr = np.asarray(values)
    if arr.size == 0:
        return arr.copy()
    k = int(size)
    if k <= 1:
        return arr.copy()
    if k % 2 == 0:
        k += 1
    pad = k // 2
    if arr.ndim != 1:
        padded = np.pad(arr, pad, mode='edge')
    else:
        padded = np.empty(arr.size + k - 1, dtype=arr.dtype)
        padded[:pad] = arr[0]
        padded[pad:pad + arr.size] = arr
        padded[pad + arr.size:] = arr[-1]
    windows = np.lib.stride_tricks.sliding_window_view(padded, k)
    return np.partition(windows, pad, axis=-1)[..., pad]


# bands: (low Hz, high Hz, threshold dB, gain dB, release ms, carrier Hz)
# floor_pct / floor_ms: how fast the sustain floor tracks; span_hz: broadband median width;
# mask_floor: minimum share kept of an above-floor bin; onset: flux ratio for an accent; accent_db
GRIP_PROFILE = dict(BASE_GRIP_PROFILE)


class AutoGain:
    """Slow level steering: 5 s history, 93rd percentile -> target; cuts 10x faster than it boosts."""

    def __init__(self, target_db=-14.0, max_boost=18.0, max_cut=12.0, rise_db_s=1.2):
        maxlen = int(5 * RATE / HOP)
        self.hist = collections.deque(maxlen=maxlen)
        self.gain_db = 0.0
        self.target = target_db; self.max_boost = max_boost; self.max_cut = max_cut; self.rise = rise_db_s
        self._buf = np.empty(maxlen, dtype=np.float64)
        self._maxlen = maxlen
        self._idx = 0
        self._count = 0
        self._dirty = 0
        self._peak = -90.0
        self._gain = 1.0

    def update(self, level_db):
        try:
            level_db = float(level_db)
        except (TypeError, ValueError):
            return self._gain
        if not math.isfinite(level_db):
            return self._gain
        if not math.isfinite(self.gain_db) or not math.isfinite(self._gain):
            self.gain_db = 0.0
            self._gain = 1.0
        if level_db > -90:
            self.hist.append(level_db)
            self._buf[self._idx] = level_db
            self._idx = (self._idx + 1) % self._maxlen
            if self._count < self._maxlen:
                self._count += 1
            self._dirty += 1
        if self._count < 40:
            return self._gain
        if self._dirty >= 8 or self._peak <= -90.0:
            view = self._buf[:self._count] if self._count < self._maxlen else self._buf
            peak = float(np.percentile(view, 93.0))
            if math.isfinite(peak):
                self._peak = peak
            elif not math.isfinite(self._peak):
                self._peak = -90.0
            self._dirty = 0
        want = max(-self.max_cut, min(self.max_boost, self.target - self._peak))
        if not math.isfinite(want):
            return self._gain
        if abs(want - self.gain_db) < 1e-9:
            return self._gain
        step = self.rise * HOP / RATE
        if want < self.gain_db:
            self.gain_db = max(want, self.gain_db - 10 * step)
        else:
            self.gain_db = min(want, self.gain_db + step)
        self._gain = 10 ** (self.gain_db / 20)
        return self._gain


class STFT:
    """Shared per-channel spectrum."""

    def __init__(self):
        self.win = np.hanning(NFFT).astype(np.float32)
        self.buf = np.zeros(NFFT, np.float32)
        self._wbuf = np.empty(NFFT, np.float32)
        self._scale = np.float32(1.0 / (NFFT / 4))
        self._zero_mag = np.zeros(NFFT // 2 + 1, np.float32)
        self._zero_mag.setflags(write=False)
        self._tail_hops = 0

    def step(self, block, block_peak=None):
        n = len(block)
        if n == 0:
            return self._zero_mag
        if block_peak is None:
            block_peak = float(np.max(np.abs(block)))
        if block_peak >= 1e-8:
            self._tail_hops = (NFFT + HOP - 1) // HOP + 1
        elif self._tail_hops > 0:
            self._tail_hops -= 1
            if self._tail_hops == 0:
                self.buf.fill(0.0)
                return self._zero_mag
        else:
            return self._zero_mag
        if n < NFFT:
            self.buf[:-n] = self.buf[n:]
            self.buf[-n:] = block
        else:
            self.buf[:] = block[-NFFT:]
        np.multiply(self.buf, self.win, out=self._wbuf)
        return np.abs(np.fft.rfft(self._wbuf)) * self._scale


def _profile_copy(profile):
    """Independent dict/list copy of a normalized profile."""
    copy = dict(profile)
    copy['bands'] = list(profile['bands'])
    return copy


def _side_profile_params(profile):
    """Copy *profile* and derive SideAnalyzer timing and median-window parameters."""
    profile = _profile_copy(profile)
    rise = 1 - math.exp(-HOP / RATE / (profile['floor_ms'] / 1000))
    fall = 1 - math.exp(
        -HOP / RATE / (profile['floor_ms'] / 1000
                       * profile['floor_pct'] / 100 / 4))
    span = max(1, int(round(profile['span_hz'] / BIN_HZ))) | 1
    return profile, rise, fall, span


def _band_mapper_params(bands):
    """Copy *bands* and derive BandMapper bin ranges and release factors."""
    bands = list(bands)
    idx = [(int(lo / BIN_HZ), max(int(lo / BIN_HZ) + 1, int(hi / BIN_HZ)))
           for lo, hi, *_ in bands]
    rel = np.array([math.exp(-HOP / RATE / (b[4] / 1000)) for b in bands])
    return bands, idx, rel


def _carrier_params(bands):
    """Derive carrier frequencies, per-sample phase table and hop phase step."""
    carriers = np.array([b[5] for b in bands], float)
    n = np.arange(HOP, dtype=np.float64)
    phases_base = (2 * np.pi / RATE) * carriers[:, None] * n[None, :]
    dphase = 2 * np.pi * carriers * HOP / RATE
    return carriers, phases_base, dphase


class SideAnalyzer:
    """Spectrum -> impact spectrum per hop (sustain floor + broadband check + onset accent).

    Sustain floor: per-bin asymmetric follower, quick to fall and slow to rise, so a held note or
    ambience settles into the floor while a hit pokes out of it."""

    def __init__(self, prof):
        self.p = {}
        self.H = None
        self.rise = 0.0
        self.fall = 0.0
        self.prev_log = None
        self.flux_hist = collections.deque(maxlen=200)
        self.enhance = 0.0
        self.lock = 0
        self.span = 1
        self.flux_lo = int(100 / BIN_HZ); self.flux_hi = int(11000 / BIN_HZ)
        self._zero_spec = np.zeros(NFFT // 2 + 1, dtype=np.float64)
        self._zero_spec.setflags(write=False)
        self._enhance_decay = math.exp(-HOP / RATE / 0.025)
        self._apply_profile(prof)

    def _apply_profile(self, prof):
        self.p, self.rise, self.fall, self.span = _side_profile_params(prof)

    def settled(self):
        return (self.H is None or float(np.max(self.H)) < 1e-9) and self.enhance < 1e-7 and self.lock == 0

    def step(self, mag, P=None, is_zero=False):
        mag = np.asarray(mag)
        if mag.size and not np.all(np.isfinite(mag)):
            mag = np.nan_to_num(mag, nan=0.0, posinf=0.0, neginf=0.0)
        if P is not None:
            P = np.asarray(P)
            if P.size and not np.all(np.isfinite(P)):
                P = np.nan_to_num(P, nan=0.0, posinf=0.0, neginf=0.0)
        if self.H is not None and not np.all(np.isfinite(self.H)):
            self.H = np.zeros_like(mag, dtype=np.float64)
        if is_zero and self.settled():
            if self.H is None:
                self.H = np.zeros_like(mag, dtype=np.float64)
            else:
                self.H.fill(0.0)
            self.enhance = 0.0
            if self.prev_log is not None:
                self.prev_log.fill(0.0)
            self.flux_hist.append(0.0)
            return self._zero_spec
        if self.H is None:
            self.H = mag.copy()
        d = mag - self.H
        self.H += np.where(d > 0, self.rise, self.fall) * d
        H = self.H
        if is_zero:
            perc = self._zero_spec
            flux = 0.0
            if self.prev_log is not None:
                self.prev_log.fill(0.0)
        else:
            if P is None:
                P = _median_filter_nearest(mag, self.span)
            mask = P ** 2 / (H ** 2 + P ** 2 + 1e-12)
            mask = np.maximum(mask, self.p['mask_floor']) * (mag > H)  # keep only energy above the sustained floor
            perc = mag * mask
            # onset (spectral flux, 1.5-11 kHz) -> short accent
            logm = np.log1p(mag[self.flux_lo:self.flux_hi] * 100)
            if not np.all(np.isfinite(logm)):
                logm = np.nan_to_num(logm, nan=0.0, posinf=0.0, neginf=0.0)
            flux = float(np.sum(np.maximum(0, logm - self.prev_log))) if self.prev_log is not None else 0.0
            if not math.isfinite(flux):
                flux = 0.0
            self.prev_log = logm
        if not math.isfinite(flux):
            flux = 0.0
        if not math.isfinite(self.enhance):
            self.enhance = 0.0
        self.flux_hist.append(flux)
        self.enhance *= self._enhance_decay
        if self.lock > 0:
            self.lock -= 1
        elif flux > 0.5:
            med = float(np.median(self.flux_hist)) + 1e-6
            if flux / med > self.p['onset']:
                self.enhance = 1.0; self.lock = int(0.035 * RATE / HOP)
        if perc is self._zero_spec:
            return perc
        boost = 10 ** (self.p['accent_db'] * self.enhance / 20)
        return perc * boost


class BandMapper:
    """Impact spectrum -> per-band envelopes (attack ~1 ms = immediate per hop, release per band)."""

    def __init__(self, bands):
        self.bands = []
        self.idx = []
        self.rel = np.array([], dtype=np.float64)
        self.env = np.zeros(len(bands))
        self._zeros = np.zeros(len(bands), dtype=np.float64)
        self._zeros.setflags(write=False)
        self._apply_bands(bands)

    def _apply_bands(self, bands):
        self.bands, self.idx, self.rel = _band_mapper_params(bands)

    def settled(self):
        return float(np.max(self.env)) < 1e-7

    def step(self, spec, gain, is_zero=False):
        if is_zero:
            if float(np.max(self.env)) < 1e-7:
                self.env.fill(0.0)
                return self._zeros
            self.env *= self.rel
            return self.env.copy()
        out = np.empty(len(self.bands), dtype=np.float64)
        for i, ((a, b), (lo, hi, thr, gdb, rel_ms, car)) in enumerate(zip(self.idx, self.bands)):
            sl = spec[a:b]
            if not np.all(np.isfinite(sl)):
                sl = np.nan_to_num(sl, nan=0.0, posinf=0.0, neginf=0.0)
            energy = float(np.dot(sl, sl))
            rms = math.sqrt(max(0.0, energy) / (b - a)) * gain
            if not math.isfinite(rms):
                rms = 0.0
            level = 20.0 * math.log10(rms if rms > 1e-9 else 1e-9)
            x = level - thr + (gdb - 8.0)
            k, span = 4.0, 32.0
            o = max(x, 0.0) + k * math.log1p(math.exp(-abs(x) / k))
            target = 0.0 if x < -20.0 else 1.0 - math.exp(-o / span)
            if not math.isfinite(target):
                target = 0.0
            env = target if target > self.env[i] else max(target, self.env[i] * self.rel[i])
            if not math.isfinite(env):
                env = 0.0
            self.env[i] = env
            out[i] = env
        return out


def _sanitize_audio_block(block):
    """Clean non-finite samples and clamp audio to [-1, 1] without mutating."""
    arr = np.asarray(block)
    if arr.size == 0:
        return arr
    if np.all(np.isfinite(arr)):
        if float(np.min(arr)) >= -1.0 and float(np.max(arr)) <= 1.0:
            return arr
        return np.clip(arr, -1.0, 1.0)
    arr = np.nan_to_num(arr, nan=0.0, posinf=1.0, neginf=-1.0)
    return np.clip(arr, -1.0, 1.0)


class HapticEngine:
    """Stereo game audio -> (left wave, right wave).

    ``profile`` is validated and normalized on construction; invalid input
    raises :class:`ValueError` without mutating the caller's data (this is
    stricter than the legacy behavior, which silently defaulted an invalid
    ``output_gain``).  ``output_gain`` is the public target value and should
    be treated as read-only; use :meth:`reconfigure` to change it in place.
    """

    def __init__(self, profile=None):
        normalized = validate_profile(
            GRIP_PROFILE if profile is None else profile)
        self.profile = normalized
        self.output_gain = float(normalized['output_gain'])
        self._output_gain_target = self.output_gain
        self._output_gain_current = self.output_gain
        self.sl_fft, self.sr_fft = STFT(), STFT()
        self.gl = SideAnalyzer(normalized)
        self.gr = SideAnalyzer(normalized)
        self.ml = BandMapper(normalized['bands'])
        self.mr = BandMapper(normalized['bands'])
        self.carriers, self._phases_base, self._dphase = _carrier_params(
            normalized['bands'])
        self.phase = np.zeros(len(self.carriers))
        self.prev_amp_l = np.zeros(len(self.carriers)); self.prev_amp_r = np.zeros(len(self.carriers))
        self.agc = AutoGain()
        u = np.linspace(0.0, 1.0, HOP, dtype=np.float64)
        self._frac = (u * u * (3.0 - 2.0 * u))[None, :]
        self.right_phase = np.linspace(
            math.pi, 0.5 * math.pi, len(self.carriers))
        self._z_hop = np.zeros(HOP, dtype=np.float32); self._z_hop.setflags(write=False)
        self._zero_zeros = np.zeros(HOP, dtype=np.float64); self._zero_zeros.setflags(write=False)
        self._idle = False

    def reconfigure(self, profile):
        """Apply ``profile`` in place and return True when compatible.

        Invalid/non-mapping profiles raise :class:`ValueError` with no state
        changes.  A valid profile with a different band count returns False
        with no state changes.  Callers must serialize ``reconfigure()`` with
        ``process()`` (the Engine does so under its audio process lock); no
        internal lock is taken.
        """
        normalized = validate_profile(profile)
        if len(normalized['bands']) != len(self.carriers):
            return False
        if normalized == self.profile:
            return True

        # Build all replacement parameters first, then commit atomically.
        side_params = [_side_profile_params(normalized) for _ in range(2)]
        mapper_params = [_band_mapper_params(normalized['bands'])
                         for _ in range(2)]
        carriers, phases_base, dphase = _carrier_params(
            normalized['bands'])

        for side, (side_profile, rise, fall, span) in zip(
                (self.gl, self.gr), side_params):
            side.p = side_profile
            side.rise = rise
            side.fall = fall
            side.span = span
        for mapper, (bands, idx, rel) in zip(
                (self.ml, self.mr), mapper_params):
            mapper.bands = bands
            mapper.idx = idx
            mapper.rel = rel
        self.carriers = carriers
        self._phases_base = phases_base
        self._dphase = dphase
        self.profile = normalized
        self.output_gain = float(normalized['output_gain'])
        self._output_gain_target = self.output_gain
        return True

    def _synth(self, amps, prev):
        ramp = prev[:, None] + (amps - prev)[:, None] * self._frac          # per-sample amplitude ramp
        ph = self.phase[:, None] + self._phases_base
        return ramp, ph

    def _is_idle(self):
        return (self.sl_fft._tail_hops == 0 and self.sr_fft._tail_hops == 0
                and self.gl.settled() and self.gr.settled()
                and self.ml.settled() and self.mr.settled()
                and float(np.max(np.abs(self.prev_amp_l))) < 1e-6
                and float(np.max(np.abs(self.prev_amp_r))) < 1e-6)

    def process(self, left, right):
        gain_target = self._output_gain_target
        gain_current = self._output_gain_current
        left = _sanitize_audio_block(left)
        right = _sanitize_audio_block(right)
        n = len(left)
        if n:
            hi_l, lo_l = float(left.max()), float(left.min())
            hi_r, lo_r = float(right.max()), float(right.min())
            pk_l = hi_l if hi_l >= -lo_l else -lo_l
            pk_r = hi_r if hi_r >= -lo_r else -lo_r
        else:
            pk_l = pk_r = 0.0
        peak = pk_l if pk_l >= pk_r else pk_r
        if peak < 1e-8:
            if self._idle or self._is_idle():
                if not self._idle:
                    for a in (self.gl, self.gr):
                        if a.H is None:
                            a.H = np.zeros(NFFT // 2 + 1, dtype=np.float64)
                    self._idle = True
                self.agc.update(-180.0)
                self._output_gain_current = gain_target
                return self._z_hop, self._z_hop
        else:
            self._idle = False
        if peak < 1e-8:
            g = self.agc.update(-180.0)
        else:
            rms = math.sqrt((float(np.dot(left, left)) + float(np.dot(right, right))) / (2 * len(left))) + 1e-9
            g = self.agc.update(20.0 * math.log10(rms if rms > 1e-9 else 1e-9))
        ml, mr = self.sl_fft.step(left, pk_l), self.sr_fft.step(right, pk_r)
        lz, rz = (ml is self.sl_fft._zero_mag), (mr is self.sr_fft._zero_mag)
        span = self.gl.span
        pl_ = ml if lz else _median_filter_nearest(ml, span)
        pr_ = mr if rz else _median_filter_nearest(mr, span)
        sl, sr = self.gl.step(ml, pl_, is_zero=lz), self.gr.step(mr, pr_, is_zero=rz)
        slz, srz = (sl is self.gl._zero_spec), (sr is self.gr._zero_spec)
        al, ar = self.ml.step(sl, g, is_zero=slz), self.mr.step(sr, g, is_zero=srz)
        l_silent = float(np.max(al)) == 0.0 and float(np.max(self.prev_amp_l)) == 0.0
        r_silent = float(np.max(ar)) == 0.0 and float(np.max(self.prev_amp_r)) == 0.0
        if l_silent:
            wl = self._zero_zeros
            ph = self.phase[:, None] + self._phases_base if not r_silent else None
        else:
            rl, ph = self._synth(al, self.prev_amp_l)
            wl = np.sum(rl * np.sin(ph), axis=0)
        if r_silent:
            wr = self._zero_zeros
        else:
            if l_silent:
                rr, ph = self._synth(ar, self.prev_amp_r)
            else:
                rr = self.prev_amp_r[:, None] + (ar - self.prev_amp_r)[:, None] * self._frac
            wr = np.sum(rr * np.sin(ph + self.right_phase[:, None]), axis=0)
        self.phase = (self.phase + self._dphase) % (2 * np.pi)
        self.prev_amp_l, self.prev_amp_r = al, ar
        out_l = self._z_hop if wl is self._zero_zeros else np.tanh(wl).astype(np.float32)
        out_r = self._z_hop if wr is self._zero_zeros else np.tanh(wr).astype(np.float32)
        if gain_current != gain_target:
            gain_ramp = gain_current + (gain_target - gain_current) * self._frac[0]
            out_l = np.clip(out_l * gain_ramp, -1.0, 1.0).astype(np.float32)
            out_r = np.clip(out_r * gain_ramp, -1.0, 1.0).astype(np.float32)
            self._output_gain_current = gain_target
        elif gain_target != 1.0:
            out_l = np.clip(out_l * gain_target, -1.0, 1.0).astype(np.float32)
            out_r = np.clip(out_r * gain_target, -1.0, 1.0).astype(np.float32)
        return out_l, out_r
