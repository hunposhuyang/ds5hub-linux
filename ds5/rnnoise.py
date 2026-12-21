"""Minimal ctypes wrapper for the system librnnoise (xiph RNNoise 0.2).

RNNoise expects mono float32 frames of 480 samples at 48 kHz with values in
int16 range; the adapter here handles arbitrary block sizes and normalizes
input/output to the [-1, 1] float range used by the mic pipeline.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import os
import threading
import time

import numpy as np

FRAME_SIZE = 480
SAMPLE_RATE = 48000
_INT16_SCALE = 32768.0
_LOAD_RETRY_MIN = 5.0
_LOAD_RETRY_MAX = 60.0

_lib_lock = threading.Lock()
_lib = None
_load_error = None
_loaded = False
_load_retry_at = 0.0
_load_retry_delay = _LOAD_RETRY_MIN


def _configure(lib):
    lib.rnnoise_create.argtypes = [ctypes.c_void_p]
    lib.rnnoise_create.restype = ctypes.c_void_p
    lib.rnnoise_destroy.argtypes = [ctypes.c_void_p]
    lib.rnnoise_destroy.restype = None
    lib.rnnoise_process_frame.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_float),
        ctypes.POINTER(ctypes.c_float),
    ]
    lib.rnnoise_process_frame.restype = ctypes.c_float
    if hasattr(lib, 'rnnoise_get_frame_size'):
        lib.rnnoise_get_frame_size.restype = ctypes.c_int
        size = int(lib.rnnoise_get_frame_size())
        if size != FRAME_SIZE:
            raise RuntimeError(f'unsupported rnnoise frame size {size}')


def _load(refresh=False):
    global _lib, _load_error, _loaded, _load_retry_at, _load_retry_delay
    with _lib_lock:
        if _loaded and _lib is not None:
            return _lib, _load_error
        # Treat a pristine legacy triple (_loaded=False, _lib=None,
        # _load_error=None) as an explicit reset so tests/callers that only
        # patch the old cache fields do not inherit stale backoff state.
        if not _loaded and _lib is None and _load_error is None:
            _load_retry_at = 0.0
            _load_retry_delay = _LOAD_RETRY_MIN
        now = time.monotonic()
        if (not refresh and _load_error is not None
                and now < _load_retry_at):
            return None, _load_error
        candidates = []

        def _add(value):
            if value and value not in candidates:
                candidates.append(value)

        # Packaged builds (AppImage) point DS5_LIB_DIR at bundled library
        # directories; prefer those absolute paths over system lookup.
        for entry in os.environ.get('DS5_LIB_DIR', '').split(os.pathsep):
            directory = entry.strip()
            if not directory:
                continue
            directory = os.path.abspath(directory)
            for name in ('librnnoise.so.0', 'librnnoise.so'):
                _add(os.path.join(directory, name))
        try:
            found = ctypes.util.find_library('rnnoise')
            if found:
                _add(found)
        except Exception:
            pass
        for name in ('librnnoise.so.0', 'librnnoise.so'):
            _add(name)
        errors = []
        for name in candidates:
            try:
                lib = ctypes.CDLL(name)
                _configure(lib)
                _lib = lib
                _load_error = None
                _loaded = True
                _load_retry_at = 0.0
                _load_retry_delay = _LOAD_RETRY_MIN
                return _lib, _load_error
            except (OSError, AttributeError, RuntimeError) as exc:
                errors.append(f'{name}: {exc}')
        _lib = None
        _loaded = False
        _load_error = '; '.join(errors) or 'librnnoise not found'
        _load_retry_at = now + _load_retry_delay
        _load_retry_delay = min(
            _LOAD_RETRY_MAX, _load_retry_delay * 2.0)
        return None, _load_error


def is_available(refresh=False):
    lib, _ = _load(refresh=refresh)
    return lib is not None


def load_error(refresh=False):
    _, error = _load(refresh=refresh)
    return error


class RNNoiseDenoise:
    """Streaming RNNoise denoiser for mono float32 blocks."""

    def __init__(self, sample_rate=SAMPLE_RATE):
        if int(sample_rate) != SAMPLE_RATE:
            raise ValueError('RNNoise requires a 48000 Hz sample rate')
        self._lib, self.error = _load()
        self.available = self._lib is not None
        self._state = None
        self._lock = threading.RLock()
        self._pending = np.zeros(0, dtype=np.float32)
        # One-frame prefill models RNNoise's 10 ms algorithmic latency and
        # guarantees a continuous output FIFO for arbitrary input block sizes.
        self._out = np.zeros(FRAME_SIZE, dtype=np.float32)
        if self.available:
            self._create_state()

    def _create_state(self):
        if self._lib is None:
            return
        state = self._lib.rnnoise_create(None)
        if not state:
            self._state = None
            self.available = False
            self.error = 'rnnoise_create failed'
            return
        self._state = state
        self.available = True

    def reset(self):
        with self._lock:
            self._pending = np.zeros(0, dtype=np.float32)
            self._out = np.zeros(FRAME_SIZE, dtype=np.float32)
            if self._state is not None and self._lib is not None:
                self._lib.rnnoise_destroy(self._state)
            self._state = None
            if self._lib is not None:
                self._create_state()
        return self

    def close(self):
        with self._lock:
            if self._state is not None and self._lib is not None:
                self._lib.rnnoise_destroy(self._state)
            self._state = None
            self.available = False

    def process(self, block):
        arr = np.asarray(block, dtype=np.float32)
        if arr.ndim == 2 and arr.shape[1] == 1:
            arr = arr[:, 0]
        if arr.ndim != 1:
            raise ValueError(f'RNNoise expects mono audio, got shape {arr.shape}')
        if arr.size == 0:
            return arr.copy()
        arr = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
        with self._lock:
            if not self.available or self._state is None:
                return arr.copy()
            n_in = arr.size
            if self._pending.size:
                self._pending = np.concatenate((self._pending, arr))
            else:
                self._pending = arr.copy()
            out_chunks = []
            while self._pending.size >= FRAME_SIZE:
                frame = self._pending[:FRAME_SIZE]
                self._pending = self._pending[FRAME_SIZE:]
                x = np.clip(frame, -1.0, 1.0).astype(np.float32)
                x *= _INT16_SCALE
                y = np.zeros(FRAME_SIZE, dtype=np.float32)
                self._lib.rnnoise_process_frame(
                    self._state,
                    y.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                    x.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                )
                y *= 1.0 / _INT16_SCALE
                np.clip(y, -1.0, 1.0, out=y)
                out_chunks.append(y)
            if out_chunks:
                chunk = np.concatenate(out_chunks)
                if self._out.size:
                    self._out = np.concatenate((self._out, chunk))
                else:
                    self._out = chunk
            if self._out.size >= n_in:
                out = self._out[:n_in].copy()
                self._out = self._out[n_in:]
            else:
                out = np.zeros(n_in, dtype=np.float32)
                k = self._out.size
                if k:
                    out[:k] = self._out
                self._out = np.zeros(0, dtype=np.float32)
            np.clip(out, -1.0, 1.0, out=out)
            return out

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass
