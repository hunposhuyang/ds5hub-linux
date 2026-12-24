"""Secure manifest-backed haptic WAV asset library.

This module is the control-plane owner for local, user-supplied or
user-licensed haptic assets.  Importing it never imports NumPy, so
``ds5ctl waveform list`` / manifest validation work in minimal environments;
NumPy is imported lazily only when a WAV payload is decoded into the immutable
float32 arrays of :class:`WaveformAsset`.

Security model (fail closed for the whole library):

* the root directory is resolved with ``realpath`` and must be owned by the
  effective uid with no group/other write permission;
* ``manifest.json`` is at most 64 KiB and must match the fixed schema-1
  shape; unknown keys, duplicate ids/variants, empty variants, a missing
  ``default`` variant, unsafe paths, dangling/out-of-root files, symlinks and
  size/count/duration limits reject the entire library;
* files and intermediate directories are opened relative to an open root
  directory descriptor using ``O_NOFOLLOW``/``O_DIRECTORY`` and checked with
  ``fstat`` (regular file, owner == euid, no group/other write permission)
  before a bounded read, preventing symlink/TOCTOU escapes;
* no directory scan is performed without a valid manifest.

The decoded LRU cache is bounded by decoded float32 bytes and returns
immutable :class:`WaveformAsset` objects; evicting a cache entry never
invalidates references already held by callers.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import errno
import hashlib
import json
import math
import os
import stat
import threading
from typing import Any, Mapping

from . import wav_asset
from .wav_asset import WavError, parse_wav

SCHEMA_VERSION = 1
ASSET_RATE = 48000
ASSET_CHANNELS = 2
MANIFEST_NAME = 'manifest.json'
MANIFEST_MAX_BYTES = 65536
DEFAULT_MAX_FILE_BYTES = 16777216
DEFAULT_MAX_DURATION_S = 30.0
DEFAULT_CACHE_BYTES = 33554432
DEFAULT_MAX_FILES = 256
DEFAULT_SEED = 0
VARIANT_SELECTORS = ('default', 'random', 'auto')
MAX_ASSET_ID_LEN = 256
MAX_VARIANT_NAME_LEN = 128
MAX_PATH_LEN = 1024
MAX_PATH_DEPTH = 64
MAX_DURATION = 0xFFFFFFFF

_O_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)
_O_DIRECTORY = getattr(os, 'O_DIRECTORY', 0)
_O_CLOEXEC = getattr(os, 'O_CLOEXEC', 0)
_DIR_FLAGS = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC


class AssetError(Exception):
    """Library/asset error carrying a stable ``asset_*``/``waveform_*`` code."""

    def __init__(self, code, message=''):
        self.code = str(code)
        self.message = message or self.code
        self.msg = self.message
        super().__init__(self.message)


@dataclass(frozen=True)
class AssetVariant:
    """One manifest variant entry (``name`` -> relative WAV ``file``)."""

    name: str
    file: str


@dataclass(frozen=True)
class AssetInfo:
    """Manifest-level description of one asset."""

    id: str
    variants: tuple


@dataclass(frozen=True, eq=False)
class WaveformAsset:
    """Immutable decoded stereo waveform shared by player voices.

    ``left`` and ``right`` are read-only 1-D float32 NumPy arrays backed by
    immutable byte buffers.  ``sha256`` is the hex digest of the validated WAV
    file bytes.  Frozen dataclass semantics prevent field reassignment, and
    the arrays cannot be made writeable by callers.
    """

    left: Any
    right: Any
    frames: int
    rate: int
    asset_id: str
    variant: str
    sha256: str
    duration_s: float
    bits: int = 0
    format: str = ''
    valid_bits: int = 0
    file_bytes: int = 0

    @property
    def channels(self):
        return ASSET_CHANNELS

    @property
    def sample_rate(self):
        return self.rate

    @property
    def decoded_bytes(self):
        try:
            return int(self.left.nbytes) + int(self.right.nbytes)
        except Exception:
            return int(self.frames) * 2 * 4

    @property
    def nbytes(self):
        return self.decoded_bytes

    def __repr__(self):
        return (
            f'WaveformAsset(asset_id={self.asset_id!r}, '
            f'variant={self.variant!r}, frames={self.frames!r}, '
            f'rate={self.rate!r}, duration_s={self.duration_s:.6f}, '
            f'sha256={self.sha256!r})')


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_seed_value(seed):
    if seed is None:
        return None
    if not _is_int(seed) or seed < 0 or seed > 0xFFFFFFFF:
        raise AssetError(
            'waveform_invalid_request',
            'seed must be None or an integer in [0, 2^32-1]')
    return int(seed)


def _variant_name(item):
    if isinstance(item, str):
        return item
    if isinstance(item, Mapping):
        name = item.get('name')
    else:
        name = getattr(item, 'name', None)
    if not isinstance(name, str) or not name:
        raise AssetError(
            'waveform_unknown_variant', 'invalid variant description')
    return name


def select_variant(variants, asset_id, variant='default', seed=None,
                   default_seed=DEFAULT_SEED):
    """Deterministic pure variant selector.

    ``variant`` is limited to ``'default'``/``'random'``/``'auto'``.
    ``'default'`` selects the ``default`` variant; ``'auto'`` selects the
    only variant when there is one and otherwise behaves like ``'random'``.
    Random selection computes ``sha256(f"{effective_seed}:{asset_id}")``,
    interprets the digest as a big-endian integer and takes modulo the count
    of variant names sorted lexicographically.
    """
    if not isinstance(variant, str) or variant not in VARIANT_SELECTORS:
        raise AssetError(
            'waveform_invalid_variant',
            "variant must be 'default', 'random' or 'auto'")
    names = [_variant_name(item) for item in variants]
    if not names or len(set(names)) != len(names):
        raise AssetError(
            'waveform_unknown_variant',
            'variant list is empty or contains duplicate names')
    if not isinstance(asset_id, str) or not asset_id:
        raise AssetError(
            'waveform_unknown_variant', 'asset id must be a non-empty string')
    if seed is not None:
        _validate_seed_value(seed)
    if not _is_int(default_seed) or not 0 <= default_seed <= 0xFFFFFFFF:
        raise AssetError(
            'waveform_invalid_request',
            'default_seed must be an integer in [0, 2^32-1]')

    ordered = sorted(names)
    if variant == 'default':
        if 'default' in names:
            return 'default'
        raise AssetError(
            'waveform_unknown_variant',
            f"asset {asset_id!r} has no 'default' variant")
    if variant == 'auto' and len(ordered) == 1:
        chosen = ordered[0]
    else:
        effective_seed = default_seed if seed is None else int(seed)
        digest = hashlib.sha256(
            f'{effective_seed}:{asset_id}'.encode('utf-8')).digest()
        index = int.from_bytes(digest, 'big') % len(ordered)
        chosen = ordered[index]
    if chosen not in names:
        raise AssetError(
            'waveform_unknown_variant',
            f'selected variant {chosen!r} is not present for {asset_id!r}')
    return chosen


# Compatibility alias for callers preferring ``choose_variant``.
choose_variant = select_variant


def _decode_parsed_wav(parsed, raw, asset_id, variant):
    """Decode parsed WAV bytes into read-only float32 arrays (lazy NumPy)."""
    import numpy as np  # lazy: top-level module stays numpy-free

    pcm = parsed.pcm_bytes
    if parsed.format == wav_asset.FLOAT:
        values = np.frombuffer(pcm, dtype='<f4').astype(np.float64)
    elif parsed.bits == 16:
        values = (
            np.frombuffer(pcm, dtype='<i2').astype(np.float64)
            * (1.0 / 32768.0)
        )
    elif parsed.bits == 24:
        raw_bytes = np.frombuffer(pcm, dtype=np.uint8)
        if raw_bytes.size:
            triples = raw_bytes.reshape(-1, 3).astype(np.int32)
            ints = (triples[:, 0]
                    | (triples[:, 1] << 8)
                    | (triples[:, 2] << 16))
            ints = np.where(ints & 0x800000, ints - 0x1000000, ints)
            values = ints.astype(np.float64) * (1.0 / 8388608.0)
        else:
            values = np.zeros(0, dtype=np.float64)
    elif parsed.bits == 32:
        values = (
            np.frombuffer(pcm, dtype='<i4').astype(np.float64)
            * (1.0 / 2147483648.0)
        )
    else:  # pragma: no cover - parse_wav already rejects other depths
        raise AssetError(
            'asset_unsupported_format',
            f'unsupported PCM bit depth {parsed.bits}')

    if parsed.channels == 2:
        frames = parsed.frames
        if frames:
            frames_values = values.reshape(frames, 2)
            left_array = np.ascontiguousarray(
                frames_values[:, 0], dtype=np.float32)
            right_array = np.ascontiguousarray(
                frames_values[:, 1], dtype=np.float32)
        else:
            left_array = np.zeros(0, dtype=np.float32)
            right_array = np.zeros(0, dtype=np.float32)
    elif parsed.channels == 1:
        left_array = np.ascontiguousarray(values, dtype=np.float32)
        right_array = left_array.copy()
    else:  # pragma: no cover - library parse pins channels=2
        raise AssetError('asset_channel_count', 'only stereo/mono supported')

    # Back the arrays with immutable bytes so callers cannot flip WRITEABLE
    # back to True or mutate shared cached buffers.
    left = np.frombuffer(left_array.tobytes(), dtype='<f4')
    right = np.frombuffer(right_array.tobytes(), dtype='<f4')
    if parsed.frames == 0:
        left = left.reshape(0)
        right = right.reshape(0)
    if left.ndim != 1 or right.ndim != 1:
        left = left.reshape(-1)
        right = right.reshape(-1)
    left.setflags(write=False)
    right.setflags(write=False)

    size = len(raw)
    digest = hashlib.sha256(raw).hexdigest()
    return WaveformAsset(
        left=left,
        right=right,
        frames=parsed.frames,
        rate=parsed.rate,
        asset_id=asset_id,
        variant=variant,
        sha256=digest,
        duration_s=(float(parsed.frames) / float(parsed.rate)
                    if parsed.rate else 0.0),
        bits=parsed.bits,
        format=parsed.format,
        valid_bits=parsed.valid_bits,
        file_bytes=size,
    )


def decode_wav_data(data, *, asset_id='probe', variant='default',
                    max_duration_s=None, rate=ASSET_RATE,
                    channels=ASSET_CHANNELS):
    """Parse and decode WAV bytes into an immutable :class:`WaveformAsset`.

    Convenience entry point for tools/tests; imports NumPy lazily via
    :func:`_decode_parsed_wav`.
    """
    if not isinstance(asset_id, str) or not asset_id:
        raise AssetError('asset_unknown', 'asset_id must be a non-empty string')
    if not isinstance(variant, str) or not variant:
        raise AssetError('waveform_unknown_variant', 'variant must be non-empty')
    try:
        parsed = parse_wav(
            data, sample_rate=rate, channels=channels,
            max_duration_s=max_duration_s)
    except WavError as exc:
        raise AssetError(exc.code, exc.message) from None
    raw = data if isinstance(data, bytes) else bytes(data)
    return _decode_parsed_wav(parsed, raw, asset_id, variant)


def _reject_json_constant(token):
    raise ValueError(f'unsupported JSON constant: {token}')


def _reject_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'duplicate JSON key: {key!r}')
        result[key] = value
    return result


def _has_control_or_surrogate(text):
    for ch in text:
        code = ord(ch)
        if code < 0x20 or 0x7f <= code <= 0x9f or 0xd800 <= code <= 0xdfff:
            return True
    return False


def _validate_name(value, what, max_len):
    if not isinstance(value, str) or not value:
        raise AssetError(
            'asset_manifest_invalid', f'{what} must be a non-empty string')
    if len(value) > max_len:
        raise AssetError(
            'asset_manifest_invalid', f'{what} is too long')
    if _has_control_or_surrogate(value):
        raise AssetError(
            'asset_manifest_invalid', f'{what} contains control characters')
    return value


def _validate_relative_manifest_path(file):
    if not isinstance(file, str) or not file:
        raise AssetError(
            'asset_manifest_invalid', 'variant file must be a non-empty string')
    if len(file) > MAX_PATH_LEN:
        raise AssetError('asset_manifest_invalid', 'manifest path is too long')
    if _has_control_or_surrogate(file) or '\x00' in file:
        raise AssetError(
            'asset_manifest_invalid',
            'manifest path contains control characters')
    if file.startswith('/'):
        raise AssetError(
            'asset_manifest_invalid', 'absolute manifest paths are rejected')
    parts = file.split('/')
    if len(parts) > MAX_PATH_DEPTH:
        raise AssetError('asset_manifest_invalid', 'manifest path is too deep')
    for part in parts:
        if part in ('', '.', '..'):
            raise AssetError(
                'asset_manifest_invalid',
                'manifest paths must not contain empty, "." or ".." segments')
    return tuple(parts)


def _component_is_symlink(dir_fd, name):
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode)


def _translate_open_error(exc, path, *, manifest=False):
    code = exc.errno
    if code == errno.ENOENT:
        err = 'asset_manifest_missing' if manifest else 'asset_file_missing'
    elif code == errno.ELOOP:
        err = 'asset_manifest_invalid' if manifest else 'asset_symlink'
    elif code in (errno.EACCES, errno.EPERM):
        err = 'asset_manifest_invalid' if manifest else 'asset_permission_denied'
    elif code in (errno.ENAMETOOLONG, errno.EINVAL):
        err = 'asset_manifest_invalid' if manifest else 'asset_path_invalid'
    else:
        err = 'asset_manifest_invalid' if manifest else 'asset_io_error'
    return AssetError(err, f'{path}: {exc.strerror or exc}')


class HapticAssetLibrary:
    """Fail-closed local WAV asset library with deterministic variants.

    Parameters mirror the opt-in configuration keys; all paths/times are
    validated up front.  ``refresh()`` re-reads and re-validates the whole
    manifest and referenced files, clearing the cache; on failure the library
    is left empty (fail closed) and :class:`AssetError` is raised.
    """

    def __init__(self, root, *, max_file_bytes=DEFAULT_MAX_FILE_BYTES,
                 max_duration_s=DEFAULT_MAX_DURATION_S,
                 cache_bytes=DEFAULT_CACHE_BYTES,
                 max_files=DEFAULT_MAX_FILES, default_seed=DEFAULT_SEED):
        if not _is_int(max_file_bytes) or max_file_bytes <= 0:
            raise ValueError('max_file_bytes must be a positive integer')
        if isinstance(max_duration_s, bool):
            raise ValueError('max_duration_s must be positive')
        try:
            max_duration = float(max_duration_s)
        except (TypeError, ValueError, OverflowError):
            raise ValueError('max_duration_s must be positive') from None
        if not math.isfinite(max_duration) or max_duration <= 0.0:
            raise ValueError('max_duration_s must be positive')
        if not _is_int(cache_bytes) or cache_bytes < 0:
            raise ValueError('cache_bytes must be a non-negative integer')
        if not _is_int(max_files) or max_files < 1:
            raise ValueError('max_files must be a positive integer')
        if not _is_int(default_seed) or not 0 <= default_seed <= 0xFFFFFFFF:
            raise ValueError('default_seed must be in [0, 2^32-1]')

        try:
            raw_root = os.fspath(root)
        except TypeError:
            raise ValueError('root must be a filesystem path') from None
        if isinstance(raw_root, bytes):
            raw_root = os.fsdecode(raw_root)
        if not isinstance(raw_root, str) or not raw_root:
            raise ValueError('root must be a non-empty filesystem path')
        if '\x00' in raw_root or _has_control_or_surrogate(raw_root):
            raise ValueError('root path contains invalid characters')
        expanded = os.path.expanduser(raw_root)
        self._root = os.path.realpath(expanded)
        self._max_file_bytes = int(max_file_bytes)
        self._max_duration_s = float(max_duration)
        self._cache_bytes = int(cache_bytes)
        self._max_files = int(max_files)
        self._default_seed = int(default_seed)

        self._lock = threading.RLock()
        self._root_fd = None
        self._assets = OrderedDict()
        self._total_variants = 0
        self._file_count = 0
        self._manifest_digest = ''
        self._manifest_bytes = 0
        self._cache = OrderedDict()
        self._cache_used = 0
        self._cache_hits = 0
        self._cache_misses = 0
        self._cache_evictions = 0
        self._root_fd = self._open_root()
        try:
            self.refresh()
        except BaseException:
            self.close()
            raise

    # -- lifecycle/properties --------------------------------------------
    @property
    def root(self):
        return self._root

    @property
    def max_file_bytes(self):
        return self._max_file_bytes

    @property
    def max_duration_s(self):
        return self._max_duration_s

    @property
    def cache_bytes(self):
        return self._cache_bytes

    @property
    def max_files(self):
        return self._max_files

    @property
    def default_seed(self):
        return self._default_seed

    def close(self):
        with self._lock:
            fd = self._root_fd
            self._root_fd = None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def __del__(self):  # pragma: no cover - best-effort cleanup
        try:
            self.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    # -- secure file access ----------------------------------------------
    def _open_root(self):
        try:
            fd = os.open(self._root, _DIR_FLAGS)
        except OSError as exc:
            code = exc.errno
            if code == errno.ENOENT:
                err = 'asset_dir_missing'
            elif code == errno.ENOTDIR:
                err = 'asset_dir_invalid'
            elif code in (errno.EACCES, errno.EPERM):
                err = 'asset_dir_insecure'
            elif code == errno.ELOOP:
                err = 'asset_dir_invalid'
            else:
                err = 'asset_io_error'
            raise AssetError(
                err, f'{self._root}: {exc.strerror or exc}') from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISDIR(st.st_mode):
                raise AssetError(
                    'asset_dir_invalid', f'{self._root} is not a directory')
            if st.st_uid != os.geteuid():
                raise AssetError(
                    'asset_dir_insecure',
                    f'{self._root} is not owned by the effective user')
            if st.st_mode & 0o022:
                raise AssetError(
                    'asset_dir_insecure',
                    f'{self._root} is group/other writable')
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        return fd

    @staticmethod
    def _check_dir_stat(st, path):
        if not stat.S_ISDIR(st.st_mode):
            raise AssetError('asset_path_invalid', f'{path} is not a directory')
        if st.st_uid != os.geteuid():
            raise AssetError(
                'asset_dir_insecure', f'{path} is not owned by the effective user')
        if st.st_mode & 0o022:
            raise AssetError(
                'asset_dir_insecure', f'{path} is group/other writable')

    def _validate_root_fd_locked(self):
        fd = self._root_fd
        if fd is None:
            raise AssetError('asset_io_error', 'asset library is closed')
        try:
            st = os.fstat(fd)
        except OSError as exc:
            raise AssetError(
                'asset_io_error',
                f'{self._root}: {exc.strerror or exc}') from None
        if not stat.S_ISDIR(st.st_mode):
            raise AssetError(
                'asset_dir_invalid', f'{self._root} is not a directory')
        if st.st_uid != os.geteuid():
            raise AssetError(
                'asset_dir_insecure',
                f'{self._root} is not owned by the effective user')
        if st.st_mode & 0o022:
            raise AssetError(
                'asset_dir_insecure',
                f'{self._root} is group/other writable')

    def _read_relative_file(self, parts, *, manifest=False):
        """Open/read *parts* relative to the root dirfd without symlink races."""
        label = '/'.join(parts)
        root_fd = self._root_fd
        if root_fd is None:
            raise AssetError('asset_io_error', 'asset library is closed')
        limit = MANIFEST_MAX_BYTES if manifest else self._max_file_bytes
        too_large_code = (
            'asset_manifest_too_large' if manifest else 'asset_file_too_large')
        current_fd = root_fd
        owns_current = False
        file_fd = None
        try:
            for part in parts[:-1]:
                try:
                    next_fd = os.open(part, _DIR_FLAGS, dir_fd=current_fd)
                except OSError as exc:
                    if (exc.errno in (errno.ENOTDIR, errno.ELOOP)
                            and _component_is_symlink(current_fd, part)):
                        code = ('asset_manifest_invalid' if manifest
                                else 'asset_symlink')
                        raise AssetError(
                            code, f'{label}: symlink path component') from None
                    raise _translate_open_error(
                        exc, label, manifest=manifest) from None
                try:
                    st = os.fstat(next_fd)
                    self._check_dir_stat(st, f'{label}:{part}')
                except BaseException:
                    try:
                        os.close(next_fd)
                    except OSError:
                        pass
                    raise
                if owns_current:
                    try:
                        os.close(current_fd)
                    except OSError:
                        pass
                current_fd = next_fd
                owns_current = True

            final = parts[-1]
            try:
                file_fd = os.open(final, _FILE_FLAGS, dir_fd=current_fd)
            except OSError as exc:
                if (exc.errno in (errno.ELOOP, errno.ENOTDIR)
                        and _component_is_symlink(current_fd, final)):
                    code = ('asset_manifest_invalid' if manifest
                            else 'asset_symlink')
                    raise AssetError(
                        code, f'{label}: symlink file') from None
                raise _translate_open_error(
                    exc, label, manifest=manifest) from None

            try:
                st = os.fstat(file_fd)
            except OSError as exc:
                raise AssetError(
                    'asset_io_error', f'{label}: {exc.strerror or exc}') from None
            if not stat.S_ISREG(st.st_mode):
                code = 'asset_manifest_invalid' if manifest else 'asset_not_regular'
                raise AssetError(code, f'{label} is not a regular file')
            if st.st_uid != os.geteuid():
                code = 'asset_manifest_invalid' if manifest else 'asset_file_insecure'
                raise AssetError(
                    code, f'{label} is not owned by the effective user')
            if st.st_mode & 0o022:
                code = 'asset_manifest_invalid' if manifest else 'asset_file_insecure'
                raise AssetError(
                    code, f'{label} is group/other writable')
            if st.st_size > limit:
                raise AssetError(
                    too_large_code,
                    f'{label} size {st.st_size} exceeds limit {limit}')
            chunks = []
            total = 0
            while total <= limit:
                try:
                    chunk = os.read(file_fd, min(65536, limit + 1 - total))
                except OSError as exc:
                    raise AssetError(
                        'asset_io_error',
                        f'{label}: {exc.strerror or exc}') from None
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            if total > limit:
                raise AssetError(
                    too_large_code,
                    f'{label} exceeds limit {limit} bytes')
            if total != st.st_size:
                raise AssetError(
                    'asset_manifest_invalid' if manifest else 'asset_file_changed',
                    f'{label} changed while reading')
            return b''.join(chunks)
        finally:
            if file_fd is not None:
                try:
                    os.close(file_fd)
                except OSError:
                    pass
            if owns_current:
                try:
                    os.close(current_fd)
                except OSError:
                    pass

    # -- manifest parsing -------------------------------------------------
    def _parse_manifest(self, data, label='manifest.json'):
        try:
            text = data.decode('utf-8')
        except UnicodeDecodeError as exc:
            raise AssetError(
                'asset_manifest_invalid', f'{label}: invalid UTF-8: {exc}') from None
        try:
            obj = json.loads(
                text,
                parse_constant=_reject_json_constant,
                object_pairs_hook=_reject_duplicate_keys,
            )
        except (ValueError, RecursionError) as exc:
            raise AssetError(
                'asset_manifest_invalid', f'{label}: invalid JSON: {exc}') from None
        if not isinstance(obj, dict):
            raise AssetError(
                'asset_manifest_invalid', f'{label}: top-level must be an object')
        if set(obj) != {'schema', 'assets'}:
            raise AssetError(
                'asset_manifest_invalid',
                f'{label}: expected exactly keys schema/assets')
        schema = obj.get('schema')
        if not _is_int(schema) or schema != SCHEMA_VERSION:
            raise AssetError(
                'asset_manifest_invalid',
                f'{label}: schema must be integer 1')
        raw_assets = obj.get('assets')
        if not isinstance(raw_assets, list):
            raise AssetError(
                'asset_manifest_invalid', f'{label}: assets must be a list')

        assets = OrderedDict()
        total_variants = 0
        unique_files = []
        seen_files = set()
        for asset_index, raw_asset in enumerate(raw_assets):
            if not isinstance(raw_asset, dict):
                raise AssetError(
                    'asset_manifest_invalid',
                    f'{label}: assets[{asset_index}] must be an object')
            if set(raw_asset) != {'id', 'variants'}:
                raise AssetError(
                    'asset_manifest_invalid',
                    f'{label}: assets[{asset_index}] must have exactly id/variants')
            asset_id = _validate_name(
                raw_asset.get('id'),
                f'assets[{asset_index}].id', MAX_ASSET_ID_LEN)
            if asset_id in assets:
                raise AssetError(
                    'asset_manifest_invalid',
                    f'{label}: duplicate asset id {asset_id!r}')
            raw_variants = raw_asset.get('variants')
            if not isinstance(raw_variants, list) or not raw_variants:
                raise AssetError(
                    'asset_manifest_invalid',
                    f'{label}: asset {asset_id!r} variants must be a non-empty list')
            variants = []
            variant_names = set()
            for variant_index, raw_variant in enumerate(raw_variants):
                if not isinstance(raw_variant, dict):
                    raise AssetError(
                        'asset_manifest_invalid',
                        f'{label}: asset {asset_id!r} variant '
                        f'{variant_index} must be an object')
                if set(raw_variant) != {'name', 'file'}:
                    raise AssetError(
                        'asset_manifest_invalid',
                        f'{label}: asset {asset_id!r} variant must have '
                        f'exactly name/file')
                name = _validate_name(
                    raw_variant.get('name'),
                    f'asset {asset_id!r} variant name', MAX_VARIANT_NAME_LEN)
                if name in variant_names:
                    raise AssetError(
                        'asset_manifest_invalid',
                        f'{label}: duplicate variant name {name!r} '
                        f'for asset {asset_id!r}')
                variant_names.add(name)
                file_value = raw_variant.get('file')
                parts = _validate_relative_manifest_path(file_value)
                file_key = '/'.join(parts)
                if file_key not in seen_files:
                    seen_files.add(file_key)
                    unique_files.append(parts)
                    if len(unique_files) > self._max_files:
                        raise AssetError(
                            'asset_too_many_files',
                            f'{label}: manifest references more than '
                            f'{self._max_files} files')
                variants.append(AssetVariant(name=name, file=file_key))
                total_variants += 1
            if 'default' not in variant_names:
                raise AssetError(
                    'asset_manifest_invalid',
                    f'{label}: asset {asset_id!r} is missing the default variant')
            assets[asset_id] = AssetInfo(id=asset_id, variants=tuple(variants))
        return assets, total_variants, unique_files

    def _validate_manifest_files(self, unique_files):
        for parts in unique_files:
            label = '/'.join(parts)
            raw = self._read_relative_file(parts)
            try:
                parse_wav(
                    raw,
                    sample_rate=ASSET_RATE,
                    channels=ASSET_CHANNELS,
                    max_duration_s=self._max_duration_s,
                )
            except WavError as exc:
                raise AssetError(exc.code, f'{label}: {exc.message}') from None

    def _clear_cache_locked(self):
        self._cache.clear()
        self._cache_used = 0
        self._cache_hits = 0
        self._cache_misses = 0
        self._cache_evictions = 0

    def _clear_library_locked(self):
        self._assets = OrderedDict()
        self._total_variants = 0
        self._file_count = 0
        self._manifest_digest = ''
        self._manifest_bytes = 0
        self._clear_cache_locked()

    def refresh(self):
        """Re-read and validate the complete manifest/library.

        On any error the library state and cache are cleared (fail closed)
        and :class:`AssetError` is raised.  Successful refresh clears the
        decoded LRU cache and counters.
        """
        with self._lock:
            try:
                self._validate_root_fd_locked()
                raw_manifest = self._read_relative_file(
                    (MANIFEST_NAME,), manifest=True)
                assets, total_variants, unique_files = self._parse_manifest(
                    raw_manifest)
                self._validate_manifest_files(unique_files)
                self._assets = assets
                self._total_variants = total_variants
                self._file_count = len(unique_files)
                self._manifest_digest = hashlib.sha256(
                    raw_manifest).hexdigest()
                self._manifest_bytes = len(raw_manifest)
                self._clear_cache_locked()
                return None
            except BaseException as exc:
                self._clear_library_locked()
                if isinstance(exc, AssetError):
                    raise
                if isinstance(exc, Exception):
                    raise AssetError(
                        'asset_manifest_invalid', str(exc)) from None
                raise

    # -- public API -------------------------------------------------------
    def list_assets(self):
        """Return manifest asset descriptions as plain serializable dicts.

        Never imports NumPy and never reads/decodes asset files.
        """
        with self._lock:
            return [
                {
                    'id': entry.id,
                    'variants': [
                        {'name': variant.name, 'file': variant.file}
                        for variant in entry.variants
                    ],
                }
                for entry in self._assets.values()
            ]

    def clear_cache(self):
        """Drop all decoded entries and cache counters."""
        with self._lock:
            self._clear_cache_locked()

    def status(self):
        """Return a snapshot of library manifest/cache state (no NumPy)."""
        with self._lock:
            return {
                'root': self._root,
                'schema': SCHEMA_VERSION,
                'assets': len(self._assets),
                'variants': int(self._total_variants),
                'files': int(self._file_count),
                'cache_entries': len(self._cache),
                'cached_entries': len(self._cache),
                'cached_bytes': int(self._cache_used),
                'cache_bytes': int(self._cache_bytes),
                'cache_hits': int(self._cache_hits),
                'cache_misses': int(self._cache_misses),
                'evictions': int(self._cache_evictions),
                'max_file_bytes': int(self._max_file_bytes),
                'max_duration_s': float(self._max_duration_s),
                'max_files': int(self._max_files),
                'default_seed': int(self._default_seed),
                'manifest_sha256': self._manifest_digest,
                'manifest_bytes': int(self._manifest_bytes),
            }

    def _decode_manifest_file_locked(self, parts, asset_id, variant_name):
        label = '/'.join(parts)
        raw = self._read_relative_file(parts)
        try:
            parsed = parse_wav(
                raw,
                sample_rate=ASSET_RATE,
                channels=ASSET_CHANNELS,
                max_duration_s=self._max_duration_s,
            )
        except WavError as exc:
            raise AssetError(exc.code, f'{label}: {exc.message}') from None
        try:
            return _decode_parsed_wav(parsed, raw, asset_id, variant_name)
        except AssetError:
            raise
        except Exception as exc:  # decode/NumPy failure -> stable asset error
            raise AssetError(
                'asset_decode_failed', f'{label}: {exc}') from None

    def resolve(self, asset_id, variant='default', seed=None):
        """Resolve an asset/variant to an immutable cached WaveformAsset.

        Variant selection is deterministic via :func:`select_variant`.
        Decoded entries are held in an LRU bounded by decoded float32 bytes;
        entries larger than the whole cache are still returned but not cached.
        """
        if not isinstance(variant, str) or variant not in VARIANT_SELECTORS:
            raise AssetError(
                'waveform_invalid_variant',
                "variant must be 'default', 'random' or 'auto'")
        if seed is not None:
            _validate_seed_value(seed)
        with self._lock:
            self._validate_root_fd_locked()
            if not isinstance(asset_id, str) or not asset_id:
                raise AssetError(
                    'asset_unknown', 'asset_id must be a non-empty string')
            entry = self._assets.get(asset_id)
            if entry is None:
                raise AssetError(
                    'asset_unknown', f'unknown asset {asset_id!r}')
            selected = select_variant(
                entry.variants, asset_id, variant=variant, seed=seed,
                default_seed=self._default_seed)
            variant_entry = None
            for item in entry.variants:
                if item.name == selected:
                    variant_entry = item
                    break
            if variant_entry is None:
                raise AssetError(
                    'waveform_unknown_variant',
                    f'variant {selected!r} is missing for asset {asset_id!r}')
            cache_key = (asset_id, selected)
            cached = self._cache.get(cache_key)
            if cached is not None:
                self._cache.move_to_end(cache_key)
                self._cache_hits += 1
                return cached
            self._cache_misses += 1
            parts = _validate_relative_manifest_path(variant_entry.file)
            asset = self._decode_manifest_file_locked(
                parts, asset_id, selected)
            entry_bytes = asset.decoded_bytes
            if entry_bytes <= self._cache_bytes:
                while (self._cache
                       and self._cache_used + entry_bytes > self._cache_bytes):
                    _old_key, old_asset = self._cache.popitem(last=False)
                    self._cache_used -= old_asset.decoded_bytes
                    self._cache_evictions += 1
                self._cache[cache_key] = asset
                self._cache_used += entry_bytes
            return asset


__all__ = [
    'ASSET_CHANNELS', 'ASSET_RATE', 'AssetError', 'AssetInfo',
    'AssetVariant', 'DEFAULT_CACHE_BYTES', 'DEFAULT_MAX_DURATION_S',
    'DEFAULT_MAX_FILE_BYTES', 'DEFAULT_MAX_FILES', 'DEFAULT_SEED',
    'HapticAssetLibrary', 'MANIFEST_MAX_BYTES', 'MANIFEST_NAME',
    'SCHEMA_VERSION', 'VARIANT_SELECTORS', 'WaveformAsset',
    'choose_variant', 'decode_wav_data', 'select_variant',
]
