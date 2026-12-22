"""Bluetooth DualSense audio coding helpers.

Mirrors the reference pipeline: 48 kHz USB PCM -> 45 kHz reservoir ->
480-frame blocks.  Speaker blocks are encoded with Opus (48 kHz nominal,
10 ms, 160 kbit/s CBR, complexity 5); haptics blocks are averaged 15:1 to
3 kHz and converted from S16 to S8.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import math
from typing import Iterable

import numpy as np

# Opus constants (opus_defines.h)
OPUS_APPLICATION_AUDIO = 2049
OPUS_SIGNAL_MUSIC = 3001
OPUS_FRAMESIZE_10_MS = 5003

OPUS_SET_BITRATE_REQUEST = 4002
OPUS_SET_VBR_REQUEST = 4006
OPUS_SET_COMPLEXITY_REQUEST = 4010
OPUS_SET_SIGNAL_REQUEST = 4024
OPUS_SET_EXPERT_FRAME_DURATION_REQUEST = 4040
OPUS_GET_LOOKAHEAD_REQUEST = 4027
OPUS_OK = 0

INPUT_RATE = 48000
RESERVOIR_RATE = 45000
HAPTIC_RATE = 3000
OPUS_RATE = 48000
OPUS_FRAME_SAMPLES = 480
OPUS_PAYLOAD_BYTES = 200
HAPTIC_BLOCK_SAMPLES_45K = 480
HAPTIC_OUTPUT_FRAMES = 32
HAPTIC_PAYLOAD_BYTES = 64

_LIBOPUS = None
_LIBOPUS_WRAPPED = False


def _load_libopus() -> ctypes.CDLL:
    """Load libopus and configure the function prototypes once."""
    global _LIBOPUS, _LIBOPUS_WRAPPED
    if _LIBOPUS is not None:
        return _LIBOPUS

    candidates = ["libopus.so.0", "/usr/lib/libopus.so.0"]
    found = ctypes.util.find_library("opus")
    if found:
        candidates.append(found)

    last_err = None
    lib = None
    for name in candidates:
        if not name:
            continue
        try:
            lib = ctypes.CDLL(name)
            break
        except OSError as exc:
            last_err = exc
    if lib is None:
        raise RuntimeError(f"libopus could not be loaded: {last_err}")

    c_int = ctypes.c_int
    c_int16 = ctypes.c_int16
    c_int32 = ctypes.c_int32
    c_uint8 = ctypes.c_uint8
    c_float = ctypes.c_float
    c_void_p = ctypes.c_void_p
    c_char_p = ctypes.c_char_p

    lib.opus_get_version_string.argtypes = []
    lib.opus_get_version_string.restype = c_char_p

    lib.opus_strerror.argtypes = [c_int]
    lib.opus_strerror.restype = c_char_p

    lib.opus_encoder_create.argtypes = [c_int32, c_int, c_int,
                                        ctypes.POINTER(c_int)]
    lib.opus_encoder_create.restype = c_void_p
    lib.opus_encoder_destroy.argtypes = [c_void_p]
    lib.opus_encoder_destroy.restype = None
    # Variadic: (encoder, request, ...).  Declare only the fixed argument.
    lib.opus_encoder_ctl.argtypes = [c_void_p]
    lib.opus_encoder_ctl.restype = c_int
    lib.opus_encode.argtypes = [c_void_p, ctypes.POINTER(c_int16), c_int,
                                ctypes.POINTER(c_uint8), c_int32]
    lib.opus_encode.restype = c_int32

    lib.opus_decoder_create.argtypes = [c_int32, c_int, ctypes.POINTER(c_int)]
    lib.opus_decoder_create.restype = c_void_p
    lib.opus_decoder_destroy.argtypes = [c_void_p]
    lib.opus_decoder_destroy.restype = None
    lib.opus_decoder_ctl.argtypes = [c_void_p]
    lib.opus_decoder_ctl.restype = c_int
    lib.opus_decode_float.argtypes = [c_void_p, ctypes.POINTER(c_uint8), c_int32,
                                      ctypes.POINTER(c_float), c_int, c_int]
    lib.opus_decode_float.restype = c_int

    _LIBOPUS = lib
    _LIBOPUS_WRAPPED = True
    return lib


def _opus_error(lib: ctypes.CDLL, code: int) -> str:
    try:
        msg = lib.opus_strerror(int(code))
        if msg:
            return msg.decode("utf-8", "replace")
    except Exception:
        pass
    return f"error {code}"


def opus_version() -> str:
    lib = _load_libopus()
    raw = lib.opus_get_version_string()
    return raw.decode("utf-8", "replace") if raw else ""


def _float_to_int16(values: np.ndarray) -> np.ndarray:
    x = np.asarray(values, dtype=np.float32)
    x = np.nan_to_num(x, nan=0.0, posinf=1.0, neginf=-1.0)
    x = np.clip(x, -1.0, 1.0)
    y = np.rint(x * 32768.0)
    np.clip(y, -32768.0, 32767.0, out=y)
    return y.astype(np.int16)


def _to_int16_array(values, name: str = "input") -> np.ndarray:
    arr = np.asarray(values)
    if arr.ndim != 1:
        raise ValueError(f"{name} must be a 1-D array, got shape {arr.shape}")
    kind = arr.dtype.kind
    if kind == "f":
        return _float_to_int16(arr)
    if kind in "iu":
        if arr.dtype == np.int16:
            return arr
        return np.clip(arr, -32768, 32767).astype(np.int16)
    raise TypeError(f"{name} must be float or integer samples, got {arr.dtype}")


def _to_float32_array(values, name: str = "input") -> np.ndarray:
    arr = np.asarray(values)
    if arr.ndim != 1:
        raise ValueError(f"{name} must be a 1-D array, got shape {arr.shape}")
    kind = arr.dtype.kind
    if kind == "f":
        out = arr.astype(np.float32, copy=False)
        return np.nan_to_num(out, nan=0.0, posinf=1.0, neginf=-1.0)
    if kind in "iu":
        if arr.dtype == np.int16:
            return arr.astype(np.float32) / 32768.0
        return np.clip(arr, -32768, 32767).astype(np.float32) / 32768.0
    raise TypeError(f"{name} must be float or integer samples, got {arr.dtype}")


def _stereo_pair(left, right):
    l = _to_int16_array(left, "left")
    r = _to_int16_array(right, "right")
    if l.shape != r.shape:
        raise ValueError(
            f"left and right must have the same length, got {l.shape[0]} and {r.shape[0]}"
        )
    return np.stack((l, r), axis=1)


def _trunc_div(values: np.ndarray, divisor: int) -> np.ndarray:
    """Integer division truncating toward zero, matching the C reference."""
    a = np.asarray(values, dtype=np.int32)
    q = np.abs(a) // divisor
    return np.where(a < 0, -q, q).astype(np.int32)


class _LinearResampler:
    """Streaming linear resampler with exact rational phase.

    Rates 48000 -> 45000 reduce to advancing 16/15 input samples per output.
    The position is kept in 1/denominator input-sample units and one sample of
    lookahead is retained across chunks when non-integer interpolation needs it.
    """

    def __init__(self, input_rate: int = INPUT_RATE,
                 output_rate: int = RESERVOIR_RATE, integer: bool = False):
        if input_rate <= 0 or output_rate <= 0:
            raise ValueError("sample rates must be positive")
        g = math.gcd(int(input_rate), int(output_rate))
        self._step = int(input_rate) // g
        self._den = int(output_rate) // g
        self._integer = bool(integer)
        self._dtype = np.int16 if integer else np.float32
        self._plan_cache = {}
        self.reset()

    def reset(self) -> None:
        self._pos = 0
        self._tail = np.empty((0, 2), dtype=self._dtype)

    def _plan(self, n: int):
        key = (n, self._pos)
        cached = self._plan_cache.get(key)
        if cached is not None:
            return cached
        pos0 = self._pos
        n_guess = int((n * self._den - pos0) // self._step) + 2
        if n_guess <= 0:
            plan = (0, None, None, None, pos0)
        else:
            idx = np.arange(n_guess, dtype=np.int64)
            pos = pos0 + idx * self._step
            i0 = pos // self._den
            rem = pos % self._den
            valid = (i0 < n) & ((rem == 0) | (i0 + 1 < n))
            invalid = np.flatnonzero(~valid)
            n_valid = int(invalid[0]) if invalid.size else n_guess
            if n_valid <= 0:
                plan = (0, None, None, None, pos0)
            else:
                p_last = int(pos[n_valid - 1])
                i0 = i0[:n_valid]
                i1 = np.minimum(i0 + 1, n - 1)
                rem_f = rem[:n_valid].astype(np.float64) / float(self._den)
                if self._integer:
                    frac = rem_f[:, None]
                else:
                    frac = rem_f.astype(np.float32)[:, None]
                plan = (n_valid, i0, i1, frac, p_last + self._step)
        if len(self._plan_cache) >= 64:
            self._plan_cache.clear()
        self._plan_cache[key] = plan
        return plan

    def process(self, samples: np.ndarray) -> np.ndarray:
        if samples.ndim != 2 or samples.shape[1] != 2:
            raise ValueError("resampler expects shape (frames, 2)")
        if samples.shape[0] == 0:
            return np.empty((0, 2), dtype=self._dtype)
        samples = np.asarray(samples, dtype=self._dtype)
        if self._tail.shape[0]:
            buf = np.concatenate((self._tail, samples), axis=0)
        else:
            buf = samples
        n = buf.shape[0]

        n_valid, i0, i1, frac, next_pos = self._plan(n)
        if n_valid <= 0:
            self._tail = buf.copy()
            return np.empty((0, 2), dtype=self._dtype)

        if self._integer:
            a = buf[i0].astype(np.int32)
            b = buf[i1].astype(np.int32)
            v = a + frac * (b - a).astype(np.float64)
            vi = np.where(v >= 0.0, v + 0.5, v - 0.5).astype(np.int32)
            np.clip(vi, -32768, 32767, out=vi)
            out = vi.astype(np.int16)
        else:
            a = buf[i0].astype(np.float32)
            b = buf[i1].astype(np.float32)
            out = (a + frac * (b - a)).astype(np.float32)

        self._pos = next_pos
        drop = self._pos // self._den
        if drop > 0:
            if drop >= n:
                self._tail = np.empty((0, 2), dtype=self._dtype)
                self._pos -= n * self._den
            else:
                self._tail = buf[drop:].copy()
                self._pos -= drop * self._den
        else:
            self._tail = buf.copy()
        return out


class OpusEncoder:
    """Minimal ctypes wrapper around a 48 kHz stereo Opus encoder."""

    def __init__(self, sample_rate: int = OPUS_RATE, channels: int = 2,
                 bitrate: int = 160000, complexity: int = 5,
                 vbr: bool = False, signal: int = OPUS_SIGNAL_MUSIC,
                 frame_size: int = OPUS_FRAME_SAMPLES,
                 max_packet_bytes: int = OPUS_PAYLOAD_BYTES):
        channels = int(channels)
        if channels != 2:
            raise ValueError("OpusEncoder only supports stereo (2 channels)")
        self._lib = _load_libopus()
        self.sample_rate = int(sample_rate)
        self.channels = channels
        self.bitrate = int(bitrate)
        self.complexity = int(complexity)
        self.vbr = bool(vbr)
        self.signal = int(signal)
        self.frame_size = int(frame_size)
        self.max_packet_bytes = int(max_packet_bytes)
        self._handle = None
        self._closed = False

        err = ctypes.c_int(0)
        handle = self._lib.opus_encoder_create(
            self.sample_rate, self.channels, OPUS_APPLICATION_AUDIO,
            ctypes.byref(err),
        )
        if not handle or err.value != OPUS_OK:
            raise RuntimeError(
                f"opus_encoder_create failed ({err.value}): "
                f"{_opus_error(self._lib, err.value)}"
            )
        self._handle = handle
        try:
            self._ctl(OPUS_SET_BITRATE_REQUEST, self.bitrate)
            self._ctl(OPUS_SET_VBR_REQUEST, 1 if self.vbr else 0)
            self._ctl(OPUS_SET_COMPLEXITY_REQUEST, self.complexity)
            self._ctl(OPUS_SET_SIGNAL_REQUEST, self.signal)
            self._ctl(OPUS_SET_EXPERT_FRAME_DURATION_REQUEST, OPUS_FRAMESIZE_10_MS)
        except Exception:
            self.close()
            raise

    def _ctl(self, request: int, value: int) -> None:
        if self._closed or not self._handle:
            raise RuntimeError("OpusEncoder is closed")
        ret = self._lib.opus_encoder_ctl(
            self._handle, ctypes.c_int(request), ctypes.c_int(int(value))
        )
        if ret != OPUS_OK:
            raise RuntimeError(
                f"opus_encoder_ctl({request}, {value}) failed ({ret}): "
                f"{_opus_error(self._lib, ret)}"
            )

    def get_lookahead(self) -> int:
        if self._closed or not self._handle:
            raise RuntimeError("OpusEncoder is closed")
        value = ctypes.c_int32(0)
        ret = self._lib.opus_encoder_ctl(
            self._handle, ctypes.c_int(OPUS_GET_LOOKAHEAD_REQUEST),
            ctypes.byref(value),
        )
        if ret != OPUS_OK:
            raise RuntimeError(
                f"opus_encoder_ctl(GET_LOOKAHEAD) failed ({ret}): "
                f"{_opus_error(self._lib, ret)}"
            )
        return int(value.value)

    def encode(self, pcm) -> bytes:
        """Encode one 10 ms stereo frame of float32 samples in [-1, 1].

        Accepts shapes (2, frame_size), (frame_size, 2), or (frame_size,) mono.
        Returns the raw Opus packet (at most max_packet_bytes); padding to the
        fixed block payload size is left to the stream builder.
        """
        if self._closed or not self._handle:
            raise RuntimeError("OpusEncoder is closed")
        arr = np.asarray(pcm, dtype=np.float32)
        fs = self.frame_size
        if arr.ndim == 1:
            if arr.shape[0] != fs:
                raise ValueError(
                    f"mono frame must have {fs} samples, got {arr.shape[0]}"
                )
            interleaved = np.repeat(arr[:, None], 2, axis=1)
        elif arr.ndim == 2:
            if arr.shape == (2, fs):
                interleaved = arr.T
            elif arr.shape == (fs, 2):
                interleaved = arr
            else:
                raise ValueError(
                    f"stereo frame must have shape (2, {fs}) or ({fs}, 2), "
                    f"got {arr.shape}"
                )
        else:
            raise ValueError(f"pcm must be 1-D or 2-D, got shape {arr.shape}")

        i16 = _float_to_int16(np.ascontiguousarray(interleaved))
        i16 = np.ascontiguousarray(i16, dtype=np.int16)
        out_buf = (ctypes.c_uint8 * self.max_packet_bytes)()
        ret = self._lib.opus_encode(
            self._handle,
            i16.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
            fs,
            out_buf,
            self.max_packet_bytes,
        )
        if ret <= 0:
            raise RuntimeError(
                f"opus_encode failed ({ret}): {_opus_error(self._lib, ret)}"
            )
        return bytes(out_buf[:ret])

    def close(self) -> None:
        if not self._closed and self._handle:
            self._lib.opus_encoder_destroy(self._handle)
        self._handle = None
        self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


class OpusDecoder:
    """Minimal ctypes wrapper around a 48 kHz stereo Opus decoder."""

    def __init__(self, sample_rate: int = OPUS_RATE, channels: int = 2):
        channels = int(channels)
        if channels != 2:
            raise ValueError("OpusDecoder only supports stereo (2 channels)")
        self._lib = _load_libopus()
        self.sample_rate = int(sample_rate)
        self.channels = channels
        self._handle = None
        self._closed = False
        err = ctypes.c_int(0)
        handle = self._lib.opus_decoder_create(
            self.sample_rate, self.channels, ctypes.byref(err)
        )
        if not handle or err.value != OPUS_OK:
            raise RuntimeError(
                f"opus_decoder_create failed ({err.value}): "
                f"{_opus_error(self._lib, err.value)}"
            )
        self._handle = handle

    def decode(self, packet: bytes, frame_size: int = OPUS_FRAME_SAMPLES) -> np.ndarray:
        """Decode an Opus packet to float32 stereo (2, frame_size)."""
        if self._closed or not self._handle:
            raise RuntimeError("OpusDecoder is closed")
        if frame_size <= 0:
            raise ValueError("frame_size must be positive")
        data = bytes(packet) if packet is not None else b""
        if data:
            in_buf = (ctypes.c_uint8 * len(data)).from_buffer_copy(data)
            in_ptr = ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_uint8))
        else:
            in_buf = None
            in_ptr = None
        out = np.zeros((frame_size, 2), dtype=np.float32)
        ret = self._lib.opus_decode_float(
            self._handle,
            in_ptr,
            len(data),
            out.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            int(frame_size),
            0,
        )
        if ret < 0:
            raise RuntimeError(
                f"opus_decode_float failed ({ret}): {_opus_error(self._lib, ret)}"
            )
        if ret > frame_size:
            raise RuntimeError(
                f"opus_decode_float returned {ret} frames, expected <= {frame_size}"
            )
        if ret != frame_size:
            out = out[:ret]
        return np.ascontiguousarray(out.T)

    def close(self) -> None:
        if not self._closed and self._handle:
            self._lib.opus_decoder_destroy(self._handle)
        self._handle = None
        self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


class HapticDownsampler:
    """48 kHz stereo haptics -> 64-byte BT 0x92 payloads.

    Resamples 48 kHz -> 45 kHz, buffers until 480 frames at 45 kHz are
    available, averages 15:1 to 32 stereo frames at 3 kHz, converts S16 to S8
    with /256 truncation and clamping, and interleaves lane0/lane1.
    """

    def __init__(self, input_rate: int = INPUT_RATE,
                 reservoir_rate: int = RESERVOIR_RATE,
                 output_rate: int = HAPTIC_RATE):
        if int(input_rate) != INPUT_RATE or int(reservoir_rate) != RESERVOIR_RATE:
            raise ValueError("HapticDownsampler expects 48000 -> 45000 Hz")
        if int(output_rate) != HAPTIC_RATE:
            raise ValueError("HapticDownsampler expects a 3000 Hz output rate")
        self._resampler = _LinearResampler(input_rate, reservoir_rate, integer=True)
        self._ring = np.empty((0, 2), dtype=np.int16)

    def _make_payloads(self, blocks: np.ndarray) -> Iterable[bytes]:
        # blocks: (n_blocks, 480, 2) int16 -> (n_blocks, 32, 15, 2)
        n_blocks = blocks.shape[0]
        grouped = blocks.reshape(n_blocks, HAPTIC_OUTPUT_FRAMES, 15, 2)
        sums = grouped.sum(axis=2, dtype=np.int32)
        # trunc(trunc(s / 15) / 256) == trunc(s / 3840) for int32 sums.
        s8 = np.clip(_trunc_div(sums, 3840), -128, 127).astype(np.int8)
        return [s8[i].tobytes() for i in range(n_blocks)]

    def feed(self, left, right) -> list[bytes]:
        stereo = _stereo_pair(left, right)
        if stereo.shape[0] == 0:
            return []
        resampled = self._resampler.process(stereo)
        if resampled.shape[0] == 0:
            return []
        if self._ring.shape[0]:
            ring = np.concatenate((self._ring, resampled), axis=0)
        else:
            ring = resampled
        block_samples = HAPTIC_BLOCK_SAMPLES_45K
        n_blocks = ring.shape[0] // block_samples
        if n_blocks == 0:
            self._ring = ring.copy()
            return []
        used = n_blocks * block_samples
        blocks = ring[:used].reshape(n_blocks, block_samples, 2)
        payloads = self._make_payloads(blocks)
        self._ring = ring[used:].copy()
        return payloads

    def flush(self) -> list[bytes]:
        """Zero-pad any partial block into one final payload, if present."""
        if self._ring.shape[0] == 0:
            return []
        remainder = self._ring
        padded = np.zeros((HAPTIC_BLOCK_SAMPLES_45K, 2), dtype=np.int16)
        n = min(remainder.shape[0], HAPTIC_BLOCK_SAMPLES_45K)
        padded[:n] = remainder[:n]
        self._ring = np.empty((0, 2), dtype=np.int16)
        self._resampler.reset()
        return self._make_payloads(padded[None, :, :])

    def reset(self) -> None:
        """Drop partial history after an idle gap before resuming streaming."""
        self._resampler.reset()
        self._ring = np.empty((0, 2), dtype=np.int16)


class SpeakerReservoir:
    """48 kHz stereo speaker audio -> 200-byte Opus packets.

    Linear-resamples 48 kHz -> 45 kHz into a ring buffer, then encodes each
    complete 480-frame @45 kHz chunk with a nominal 48 kHz/10 ms Opus encoder.
    """

    def __init__(self, encoder: OpusEncoder | None = None):
        if encoder is None:
            self._encoder = OpusEncoder()
            self._owns_encoder = True
        else:
            self._encoder = encoder
            self._owns_encoder = False
        self._resampler = _LinearResampler(INPUT_RATE, RESERVOIR_RATE, integer=False)
        self._ring = np.empty((0, 2), dtype=np.float32)
        self._silence_frame = np.zeros((2, OPUS_FRAME_SAMPLES), dtype=np.float32)
        self._closed = False

    def _encode_block(self, block: np.ndarray) -> bytes:
        packet = self._encoder.encode(np.ascontiguousarray(block.T))
        if len(packet) > OPUS_PAYLOAD_BYTES:
            raise RuntimeError(
                f"Opus packet is {len(packet)} bytes, exceeds {OPUS_PAYLOAD_BYTES}"
            )
        if len(packet) < OPUS_PAYLOAD_BYTES:
            packet = packet + b"\x00" * (OPUS_PAYLOAD_BYTES - len(packet))
        return packet

    def feed(self, left, right) -> list[bytes]:
        if self._closed:
            raise RuntimeError("SpeakerReservoir is closed")
        l = _to_float32_array(left, "left")
        r = _to_float32_array(right, "right")
        if l.shape != r.shape:
            raise ValueError(
                f"left and right must have the same length, got {l.shape[0]} and {r.shape[0]}"
            )
        if l.shape[0] == 0:
            return []
        stereo = np.stack((l, r), axis=1).astype(np.float32, copy=False)
        resampled = self._resampler.process(stereo)
        if resampled.shape[0] == 0:
            return []
        if self._ring.shape[0]:
            ring = np.concatenate((self._ring, resampled), axis=0)
        else:
            ring = resampled
        n_blocks = ring.shape[0] // OPUS_FRAME_SAMPLES
        if n_blocks == 0:
            self._ring = ring.copy()
            return []
        used = n_blocks * OPUS_FRAME_SAMPLES
        blocks = ring[:used].reshape(n_blocks, OPUS_FRAME_SAMPLES, 2)
        packets = [self._encode_block(blocks[i]) for i in range(n_blocks)]
        self._ring = ring[used:].copy()
        return packets

    def flush(self, count: int = 1) -> list[bytes]:
        """Drop pending partial audio and return `count` silence packets."""
        if self._closed:
            raise RuntimeError("SpeakerReservoir is closed")
        self._ring = np.empty((0, 2), dtype=np.float32)
        self._resampler.reset()
        count = max(0, int(count))
        return [self._encode_block(self._silence_frame.T.copy())
                for _ in range(count)]

    def reset(self) -> None:
        """Drop partial history after an idle gap before resuming streaming."""
        if self._closed:
            return
        self._resampler.reset()
        self._ring = np.empty((0, 2), dtype=np.float32)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._owns_encoder:
            self._encoder.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def s16_bytes_to_stereo(raw: bytes) -> tuple[np.ndarray, np.ndarray]:
    """Split interleaved S16_LE stereo bytes into (left, right) int16 arrays."""
    data = bytes(raw)
    if len(data) % 4 != 0:
        raise ValueError(
            f"stereo S16_LE byte length must be a multiple of 4, got {len(data)}"
        )
    samples = np.frombuffer(data, dtype="<i2")
    return samples[0::2].copy(), samples[1::2].copy()


def stereo_to_s16_bytes(left, right) -> bytes:
    """Interleave left/right samples into S16_LE stereo bytes."""
    l = _to_int16_array(left, "left")
    r = _to_int16_array(right, "right")
    if l.shape != r.shape:
        raise ValueError(
            f"left and right must have the same length, got {l.shape[0]} and {r.shape[0]}"
        )
    out = np.empty((l.shape[0], 2), dtype="<i2")
    out[:, 0] = l
    out[:, 1] = r
    return out.tobytes()
