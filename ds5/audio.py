"""ALSA and PipeWire audio helpers for DualSense on Linux.

This module intentionally depends only on numpy + the Python standard library
(plus the system libasound.so.2 loaded with ctypes for direct ALSA playback).
"""
from __future__ import annotations

import ctypes
from dataclasses import dataclass
import glob
import json
import os
import re
import select
import subprocess
import threading
import time

import numpy as np

from . import audio_env as _audio_env
from . import audio_routing as _routing

DS_VENDOR = 0x054C
DS_PRODUCTS = (0x0CE6, 0x0DF2)
APP_NAME = 'ds5hub-linux'
# PipeWire/Pulse nodes created by releases before the rename; recognise them
# when cleaning up stale virtual sinks after an upgrade.
LEGACY_APP_NAME = 'dualsense-linux'

PROC_ASOUND_CARDS = '/proc/asound/cards'
SYS_SOUND = '/sys/class/sound'

RATE = 48000
CHANNELS = 4
# Pulse/PipeWire capture/playback buffering defaults (also referenced by the
# offline latency baseline model).
AUDIO_LATENCY_MS = 20
AUDIO_PROCESS_TIME_MS = 10


@dataclass(frozen=True)
class AudioTuning:
    """Immutable audio latency/capture tuning snapshot (ADR-0015)."""

    output_latency_ms: int = AUDIO_LATENCY_MS
    capture_latency_ms: int = AUDIO_LATENCY_MS
    capture_process_time_ms: int = AUDIO_PROCESS_TIME_MS
    capture_sink: str = ''
    capture_policy: str = 'legacy'

    def __post_init__(self):
        bounds = (
            ('output_latency_ms', self.output_latency_ms, 0, 10000),
            ('capture_latency_ms', self.capture_latency_ms, 1, 10000),
            ('capture_process_time_ms', self.capture_process_time_ms,
             1, 10000),
        )
        for name, value, low, high in bounds:
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f'{name} must be an integer, got {value!r}')
            if not low <= value <= high:
                raise ValueError(
                    f'{name} must be in {low}..{high}, got {value}')
        process = min(self.capture_process_time_ms, self.capture_latency_ms)
        if process != self.capture_process_time_ms:
            object.__setattr__(self, 'capture_process_time_ms', process)


# ALSA enum values (stable ABI).
SND_PCM_STREAM_PLAYBACK = 0
SND_PCM_ACCESS_RW_INTERLEAVED = 3
SND_PCM_FORMAT_S16_LE = 2

_EPIPE = -32
_ESTRPIPE = -86


class AudioError(RuntimeError):
    """Audio subsystem error with a user-facing message."""


class PulseNullSinkUnavailable(AudioError):
    """module-null-sink is unavailable or failed to load on the Pulse server."""


_VIRTUAL_SINK_NAME_RE = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]*')
_SINK_TARGET_RE = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.:@+-]*')


def validate_sink_target(name, label='audio sink'):
    """Validate a Pulse/PipeWire sink target name before subprocess use."""
    if (not isinstance(name, str) or not name or len(name) > 512
            or not _SINK_TARGET_RE.fullmatch(name)):
        raise AudioError(f'invalid {label} name: {name!r}')
    return name


def validate_virtual_sink_name(name):
    """Validate and return a virtual sink name safe for command arguments."""
    if not isinstance(name, str) or not _VIRTUAL_SINK_NAME_RE.fullmatch(name):
        raise AudioError(f'invalid virtual sink name: {name!r}')
    return name


def validate_virtual_sink_spec(name, channels):
    """Validate a virtual sink name/channel count; return normalized channels."""
    name = validate_virtual_sink_name(name)
    try:
        channels = int(channels)
    except (TypeError, ValueError) as exc:
        raise AudioError(f'invalid virtual sink channels: {channels!r}') from exc
    if channels < 1 or channels > 8:
        raise AudioError(f'invalid virtual sink channels: {channels}')
    return channels


def _sanitize_virtual_sink_description(description):
    if not description:
        return ''
    return re.sub(r'[^A-Za-z0-9_.-]+', '_',
                  str(description).strip()).strip('_')


def _virtual_sink_position(channels):
    if channels == 1:
        return 'MONO'
    if channels == 2:
        return 'FL FR'
    return ' '.join(['FL', 'FR'] + [f'AUX{i}' for i in range(channels - 2)])


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------

def _read_text(path):
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            return f.read().strip()
    except OSError:
        return ''


def _looks_like_bluetooth_text(text):
    """Match explicit Bluetooth markers, including standalone ``bt``."""
    return re.search(
        r'(?<![a-z0-9])(?:bluetooth|btusb|bluez|bt)(?![a-z0-9])',
        (text or '').lower()) is not None


def _parse_proc_asound_cards(path=None):
    """Parse /proc/asound/cards into {index: info-dict}."""
    path = path or PROC_ASOUND_CARDS
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.read().splitlines()
    except OSError:
        return {}
    cards = {}
    current = None
    header = re.compile(r'^\s*(\d+)\s+\[([^\]]*)\]\s*:\s*(.*)$')
    for line in lines:
        m = header.match(line)
        if m:
            idx = int(m.group(1))
            card_id = m.group(2).strip()
            rest = m.group(3).strip()
            driver, name = rest, rest
            if ' - ' in rest:
                driver, name = rest.split(' - ', 1)
            current = {
                'index': idx,
                'id': card_id,
                'driver': driver.strip(),
                'name': name.strip(),
                'longname': '',
                'bus': None,
            }
            cards[idx] = current
        elif current is not None and line.strip():
            cont = line.strip()
            current['longname'] = cont
            if (_looks_like_bluetooth_text(cont)
                    or _looks_like_bluetooth_text(current['driver'])):
                current['bus'] = 'bt'
            elif ' at usb-' in cont.lower() or 'usb' in current['driver'].lower():
                current['bus'] = 'usb'
    for c in cards.values():
        if c['bus'] is None:
            txt = ' '.join((c.get('driver', ''), c.get('name', ''),
                            c.get('longname', ''))).lower()
            if _looks_like_bluetooth_text(txt):
                c['bus'] = 'bt'
            elif 'usb' in txt or 'vhci' in txt:
                c['bus'] = 'usb'
            else:
                c['bus'] = 'unknown'
    return cards


def _usb_ids_for_card(card_dir):
    """Return (vendor, product, device_path) by walking up sysfs from card device."""
    device = os.path.join(card_dir, 'device')
    if not os.path.exists(device):
        return None
    p = os.path.realpath(device)
    for _ in range(10):
        vendor = _read_text(os.path.join(p, 'idVendor'))
        product = _read_text(os.path.join(p, 'idProduct'))
        if vendor and product:
            try:
                return int(vendor, 16), int(product, 16), p
            except ValueError:
                return None
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    return None


def list_dualsense_cards(asound_cards=None, sys_sound=None):
    """Return info dicts for all ALSA cards that are USB DualSense devices."""
    asound_path = asound_cards or PROC_ASOUND_CARDS
    sys_root = sys_sound or SYS_SOUND
    proc_cards = _parse_proc_asound_cards(asound_path)
    found = []
    for card_dir in sorted(glob.glob(os.path.join(sys_root, 'card*'))):
        base = os.path.basename(card_dir)
        m = re.match(r'card(\d+)$', base)
        if not m:
            continue
        idx = int(m.group(1))
        pinfo = proc_cards.get(idx, {})
        ids = _usb_ids_for_card(card_dir)
        if ids is not None:
            vendor, product, devpath = ids
            if vendor != DS_VENDOR or product not in DS_PRODUCTS:
                continue
            name = pinfo.get('name') or _read_text(
                os.path.join(devpath, 'product')) or pinfo.get('id', '')
            bus = pinfo.get('bus') or 'usb'
            device_path = devpath
        else:
            # Some virtual/test setups expose the card in /proc/asound/cards
            # (name contains DualSense) but without USB id sysfs files.
            cid = _read_text(os.path.join(card_dir, 'id')) or pinfo.get('id', '')
            name = pinfo.get('name', '')
            longname = pinfo.get('longname', '')
            blob = ' '.join((cid, name, longname)).lower()
            if 'dualsense' not in blob:
                continue
            vendor = DS_VENDOR
            product = 0x0DF2 if 'edge' in blob else 0x0CE6
            bus = pinfo.get('bus') or 'usb'
            device_path = os.path.join(card_dir, 'device')

        cid = _read_text(os.path.join(card_dir, 'id')) or pinfo.get('id', '')
        if not name and proc_cards.get(idx):
            name = proc_cards[idx].get('name', '')
        found.append({
            'index': idx,
            'id': cid,
            'name': name,
            'vendor': vendor,
            'product': product,
            'bus': bus,
            'is_edge': product == 0x0DF2,
            'sysfs': card_dir,
            'device_path': device_path,
            'longname': pinfo.get('longname', ''),
            'driver': pinfo.get('driver', ''),
        })
    return found


def find_dualsense_card(predicate=None, prefer_bus=None, prefer_name=None,
                        asound_cards=None, sys_sound=None):
    """Return the ALSA card index for a connected DualSense.

    Optional predicate/prefer_bus/prefer_name narrow the choice when several
    DualSense cards exist (a match is preferred, not strictly required).
    """
    cards = list_dualsense_cards(asound_cards=asound_cards, sys_sound=sys_sound)
    if not cards:
        raise AudioError(
            'No DualSense ALSA card found (expected USB vendor 054c with '
            'product 0ce6/0df2 in /proc/asound/cards and /sys/class/sound)')

    def _preferred(items):
        out = list(items)
        if callable(predicate):
            prefs = [c for c in out if predicate(c)]
            if prefs:
                out = prefs
        if prefer_bus:
            prefs = [c for c in out if str(c.get('bus', '')).lower() == prefer_bus.lower()]
            if prefs:
                out = prefs
        if prefer_name:
            needle = prefer_name.lower()
            prefs = [c for c in out
                     if needle in (str(c.get('name', '')) + ' ' +
                                   str(c.get('id', '')) + ' ' +
                                   str(c.get('longname', ''))).lower()]
            if prefs:
                out = prefs
        return out

    cards = _preferred(cards)
    cards.sort(key=lambda c: c['index'])
    return cards[0]['index']


# ---------------------------------------------------------------------------
# Direct ALSA 4-channel output
# ---------------------------------------------------------------------------

_ALSA_LIB = None


def _load_alsa():
    global _ALSA_LIB
    if _ALSA_LIB is not None:
        return _ALSA_LIB
    try:
        lib = ctypes.CDLL('libasound.so.2')
    except OSError as exc:
        raise AudioError(f'Cannot load libasound.so.2: {exc}') from exc
    lib.snd_pcm_open.argtypes = [
        ctypes.POINTER(ctypes.c_void_p), ctypes.c_char_p,
        ctypes.c_int, ctypes.c_int]
    lib.snd_pcm_open.restype = ctypes.c_int
    lib.snd_pcm_set_params.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
        ctypes.c_uint, ctypes.c_uint, ctypes.c_int, ctypes.c_uint]
    lib.snd_pcm_set_params.restype = ctypes.c_int
    lib.snd_pcm_writei.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
    lib.snd_pcm_writei.restype = ctypes.c_long
    lib.snd_pcm_recover.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    lib.snd_pcm_recover.restype = ctypes.c_int
    lib.snd_pcm_drain.argtypes = [ctypes.c_void_p]
    lib.snd_pcm_drain.restype = ctypes.c_int
    lib.snd_pcm_drop.argtypes = [ctypes.c_void_p]
    lib.snd_pcm_drop.restype = ctypes.c_int
    lib.snd_pcm_close.argtypes = [ctypes.c_void_p]
    lib.snd_pcm_close.restype = ctypes.c_int
    if hasattr(lib, 'snd_strerror'):
        lib.snd_strerror.argtypes = [ctypes.c_int]
        lib.snd_strerror.restype = ctypes.c_char_p
    _ALSA_LIB = lib
    return lib


def _alsa_strerror(lib, code):
    try:
        if hasattr(lib, 'snd_strerror'):
            s = lib.snd_strerror(int(code))
            if s:
                return s.decode('utf-8', 'replace')
    except Exception:
        pass
    return f'error {code}'


def float32_to_s16(frames, channels=CHANNELS):
    """Clip float32 audio in [-1, 1] and convert to interleaved int16."""
    arr = np.asarray(frames)
    if arr.ndim != 2 or arr.shape[1] != channels:
        raise ValueError(
            f'expected float array shape (n, {channels}), got {arr.shape}')
    arr = arr.astype(np.float32, copy=False)
    arr = np.nan_to_num(arr, nan=0.0, posinf=1.0, neginf=-1.0)
    clipped = np.clip(arr, -1.0, 1.0)
    # Asymmetric s16 mapping: -1.0 -> -32768, +1.0 -> +32767.
    scaled = np.where(clipped <= -1.0, -32768.0, np.rint(clipped * 32767.0))
    return np.ascontiguousarray(scaled.astype(np.int16))


class AlsaOut:
    """4-channel 48 kHz S16_LE playback direct to hw:<card>,0."""

    def __init__(self, card=None, device=0, rate=RATE, channels=CHANNELS,
                 latency_us=20000):
        self.card = card
        self.device = int(device)
        self.rate = int(rate)
        self.channels = int(channels)
        self.latency_us = int(latency_us)
        self._lib = None
        self._pcm = None
        self._lock = threading.RLock()

    @property
    def is_open(self):
        with self._lock:
            return self._pcm is not None

    @property
    def pcm_name(self):
        card = self.card if self.card is not None else '?'
        return f'hw:{card},{self.device}'

    @staticmethod
    def floats_to_s16(frames, channels=CHANNELS):
        return float32_to_s16(frames, channels=channels)

    def open(self):
        with self._lock:
            if self._pcm is not None:
                return self
            if self.card is None:
                self.card = find_dualsense_card(prefer_bus='usb')
            lib = _load_alsa()
            pcm = ctypes.c_void_p()
            name = f'hw:{self.card},{self.device}'.encode()
            rc = lib.snd_pcm_open(ctypes.byref(pcm), name,
                                  SND_PCM_STREAM_PLAYBACK, 0)
            if rc < 0:
                raise AudioError(
                    f'cannot open ALSA playback device {name.decode()}: '
                    f'{_alsa_strerror(lib, rc)} (code {rc}); '
                    f'device may be busy or in use by PipeWire')
            rc = lib.snd_pcm_set_params(
                pcm, SND_PCM_FORMAT_S16_LE, SND_PCM_ACCESS_RW_INTERLEAVED,
                self.channels, self.rate, 1, self.latency_us)
            if rc < 0:
                msg = _alsa_strerror(lib, rc)
                try:
                    lib.snd_pcm_close(pcm)
                except Exception:
                    pass
                raise AudioError(
                    f'cannot configure ALSA device {name.decode()} '
                    f'({self.channels}ch {self.rate}Hz S16_LE): {msg} (code {rc})')
            self._lib = lib
            self._pcm = pcm
            return self

    def _write_all(self, arr):
        with self._lock:
            if self._pcm is None:
                raise AudioError('AlsaOut is not open; call open() first')
            lib = self._lib
            pcm = self._pcm
            total = int(arr.shape[0])
            offset = 0
            stalls = 0
            while offset < total:
                chunk = arr[offset:]
                ptr = chunk.ctypes.data_as(ctypes.c_void_p)
                n = lib.snd_pcm_writei(pcm, ptr, chunk.shape[0])
                if n < 0:
                    err = int(n)
                    rec = lib.snd_pcm_recover(pcm, err, 1)
                    if rec < 0:
                        raise AudioError(
                            f'ALSA write failed on {self.pcm_name}: '
                            f'{_alsa_strerror(lib, err)} (code {err}); '
                            f'recover failed: {_alsa_strerror(lib, rec)}')
                    stalls += 1
                    if stalls > 100:
                        raise AudioError(
                            f'ALSA write failed repeatedly on {self.pcm_name}: '
                            f'{_alsa_strerror(lib, err)} (code {err})')
                    continue
                if n == 0:
                    stalls += 1
                    if stalls > 100:
                        raise AudioError(
                            f'ALSA write made no progress on {self.pcm_name}')
                    time.sleep(0.001)
                    continue
                offset += int(n)
                stalls = 0

    def write_interleaved(self, frames):
        arr = np.asarray(frames)
        if arr.ndim != 2 or arr.shape[1] != self.channels:
            raise ValueError(
                f'expected int16 array shape (n, {self.channels}), got {arr.shape}')
        if arr.dtype != np.int16:
            arr = arr.astype(np.int16)
        arr = np.ascontiguousarray(arr)
        if arr.shape[0] == 0:
            return
        self._write_all(arr)

    def write_floats(self, frames):
        arr = np.asarray(frames)
        if arr.ndim != 2 or arr.shape[1] != self.channels:
            raise ValueError(
                f'expected float array shape (n, {self.channels}), got {arr.shape}')
        s16 = float32_to_s16(arr, channels=self.channels)
        self.write_interleaved(s16)

    def close(self):
        with self._lock:
            pcm = self._pcm
            lib = self._lib
            self._pcm = None
            self._lib = None
            if pcm is None:
                return
            if lib is not None:
                # Let the small ring buffer finish (e.g. short haptic burst)
                # then close. Tolerate errors if the device disappeared; the
                # native handle must always be closed even if drain fails.
                try:
                    lib.snd_pcm_drain(pcm)
                except Exception:
                    pass
                try:
                    lib.snd_pcm_close(pcm)
                except Exception:
                    pass

    def __enter__(self):
        return self.open()

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


# ---------------------------------------------------------------------------
# PulseAudio/PipeWire helper subprocesses
# ---------------------------------------------------------------------------

# Compatibility alias; the shared tuple lives in ds5.audio_env.
_STRIPPED_ENV_KEYS = _audio_env.STRIPPED_ENV_KEYS

_PW_CAT_RAW_SUPPORT = None


_DANGEROUS_ENV_PREFIXES = (
    'LD_', 'PYTHON', 'SUDO_', 'PKEXEC_', 'GCONV_', 'GI_', 'GSETTINGS_',
    'GDK_PIXBUF_', 'DS5_',
)


def sanitize_audio_env(env):
    """Validate a caller-provided env dict and strip loader/Python overrides."""
    if env is None:
        return None
    if not isinstance(env, dict):
        raise AudioError('invalid audio environment')
    clean = {}
    for key, value in env.items():
        if (not isinstance(key, str) or not isinstance(value, str)
                or not key or '=' in key or '\x00' in key or '\x00' in value):
            raise AudioError('invalid audio environment entry')
        if key in _STRIPPED_ENV_KEYS or key.startswith(_DANGEROUS_ENV_PREFIXES):
            continue
        clean[key] = value
    return clean


def host_env(env=None):
    """Return a copy of the host environment safe for external commands.

    AppImage/AppDir launchers inject library and Python search paths that
    break system tools (PipeWire, pactl, parec, pw-cat).  Remove those while
    keeping session/socket variables such as XDG_RUNTIME_DIR,
    DBUS_SESSION_BUS_ADDRESS, PULSE_SERVER and DISPLAY intact.
    """
    return _audio_env.host_env(env)


def pw_cat_supports_raw(refresh=False):
    """Whether pw-cat supports the raw + properties playback/capture mode.

    PipeWire 0.3.48 ships a pw-cat without --raw or -P/--properties, so the
    caller must fall back to the pipewire-pulse compatible pacat/parec
    commands there.  The result is cached; pass refresh=True to re-probe.
    """
    global _PW_CAT_RAW_SUPPORT
    if _PW_CAT_RAW_SUPPORT is not None and not refresh:
        return bool(_PW_CAT_RAW_SUPPORT)
    supported = False
    try:
        p = subprocess.run(
            ['pw-cat', '--help'], capture_output=True, text=True,
            errors='replace', timeout=2.0, env=host_env())
        out_text = getattr(p, 'stdout', '')
        err_text = getattr(p, 'stderr', '')
        if isinstance(out_text, (bytes, bytearray)):
            out_text = out_text.decode('utf-8', 'replace')
        if isinstance(err_text, (bytes, bytearray)):
            err_text = err_text.decode('utf-8', 'replace')
        text = f'{out_text or ""}\n{err_text or ""}'
        has_raw = re.search(r'(?:^|[\s,])--raw(?:\s|,|=|$)', text) is not None
        has_properties = (
            re.search(r'(?:^|[\s,])--properties(?:\s|,|=|$)', text) is not None
            or re.search(r'(?:^|[\s,])-P(?:\s|,|=|$)', text) is not None)
        supported = bool(has_raw and has_properties)
    except (OSError, subprocess.SubprocessError):
        supported = False
    _PW_CAT_RAW_SUPPORT = supported
    return supported


def _run_cmd(cmd, timeout=3.0, **kwargs):
    if kwargs.get('env') is None:
        kwargs['env'] = host_env()
    try:
        p = subprocess.run(cmd, capture_output=True, text=True,
                           errors='replace', timeout=timeout, **kwargs)
        return p.returncode, p.stdout, p.stderr
    except FileNotFoundError:
        return 127, '', f'{cmd[0]}: not found'
    except subprocess.TimeoutExpired:
        return 124, '', f'{cmd[0]}: timed out'
    except OSError as exc:
        return 1, '', str(exc)


def run_command(cmd, timeout=3.0, **kwargs):
    """Public subprocess seam preserving patches to the legacy _run_cmd."""
    return _run_cmd(cmd, timeout=timeout, **kwargs)


def pactl_default_sink():
    rc, out, _ = _run_cmd(['pactl', 'get-default-sink'], timeout=2.0)
    if rc == 0 and out.strip():
        return out.strip().splitlines()[0].strip()
    rc, out, _ = _run_cmd(['pactl', 'info'], timeout=2.0)
    if rc == 0:
        for line in out.splitlines():
            if line.startswith('Default Sink:'):
                return line.split(':', 1)[1].strip()
    rc, out, _ = _run_cmd(['pactl', 'list', 'short', 'sinks'], timeout=2.0)
    if rc == 0:
        for line in out.splitlines():
            parts = line.split('\t')
            if len(parts) >= 2:
                return parts[1]
    return None


def list_pulse_sinks():
    """Return available Pulse/PipeWire sink names in server order."""
    rc, out, _ = _run_cmd(['pactl', 'list', 'short', 'sinks'], timeout=2.0)
    if rc == 0:
        names = []
        for line in out.splitlines():
            parts = line.split('\t')
            if len(parts) < 2:
                parts = line.split()
            if len(parts) >= 2:
                name = parts[1].strip()
                if name and name not in names:
                    names.append(name)
        return names
    try:
        items = _pactl_json_items('sinks')
    except AudioError:
        return []
    names = []
    for item in items:
        name = str(item.get('name', '')).strip()
        if name and name not in names:
            names.append(name)
    return names


def set_pulse_default_sink(sink_name):
    """Set the Pulse/PipeWire default sink explicitly (returns success)."""
    if not isinstance(sink_name, str) or not sink_name.strip():
        return False
    rc, _, _ = _run_cmd(
        ['pactl', 'set-default-sink', sink_name.strip()], timeout=2.0)
    return rc == 0


def set_pulse_sink_volume(sink_name, percent=100):
    """Set a Pulse/PipeWire sink volume (returns success)."""
    rc, _, _ = run_command(
        ['pactl', 'set-sink-volume', sink_name, f'{int(percent)}%'],
        timeout=2.0)
    return rc == 0


def resolve_monitor_source(sink=None, source=None):
    if source:
        return source
    if sink:
        return sink if sink.endswith('.monitor') else sink + '.monitor'
    default_sink = pactl_default_sink()
    if not default_sink:
        raise AudioError(
            'Cannot determine default PulseAudio/PipeWire sink for MonitorTap; '
            'pass sink= or source= explicitly')
    return default_sink if default_sink.endswith('.monitor') else default_sink + '.monitor'


# ---------------------------------------------------------------------------
# Pure PipeWire sink/default/layout queries (no pactl/pulse dependency)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PwSinkLayout:
    """Channel layout advertised by a native PipeWire Audio/Sink node."""

    node_name: str = ''
    channels: int | None = None
    channel_map: str | None = None
    source: str = ''


def _valid_pw_node_name(name):
    if not isinstance(name, str):
        return False
    if not name or len(name) > 512 or name.startswith('-'):
        return False
    for ch in name:
        code = ord(ch)
        if ch.isspace() or code < 0x20 or code == 0x7f:
            return False
    return True


def _parse_pw_audio_channels(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        count = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return count if count > 0 else None


def _parse_pw_audio_position(value):
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        tokens = [str(part).strip() for part in value]
    else:
        text = str(value).strip()
        if text.startswith('[') and text.endswith(']'):
            text = text[1:-1]
        tokens = [part.strip() for part in text.split(',')]
        if len(tokens) == 1 and ' ' in tokens[0]:
            tokens = tokens[0].split()
    tokens = [token.strip().strip('"').strip("'") for token in tokens]
    tokens = [token for token in tokens if token]
    if not tokens:
        return None
    return ','.join(tokens)


def _pw_dump_node_sinks(data):
    sinks = []
    if not isinstance(data, list):
        return sinks
    for obj in data:
        if not isinstance(obj, dict):
            continue
        if obj.get('type') != 'PipeWire:Interface:Node':
            continue
        info = obj.get('info') or {}
        props = info.get('props') or {}
        if not isinstance(props, dict):
            continue
        if str(props.get('media.class', '')) != 'Audio/Sink':
            continue
        name = str(props.get('node.name', '')).strip()
        if not _valid_pw_node_name(name):
            continue
        node_id = obj.get('id')
        sinks.append({
            'id': node_id,
            'node_id': node_id,
            'object_id': node_id,
            'name': name,
            'node_name': name,
            'description': str(
                props.get('node.description', '')
                or props.get('device.description', '')),
            'channels': _parse_pw_audio_channels(
                props.get('audio.channels')),
            'channel_map': _parse_pw_audio_position(
                props.get('audio.position')),
        })
    return sinks


def pw_list_sinks(timeout=2.0, env=None):
    """Return native PipeWire Audio/Sink nodes from ``pw-dump``."""
    data = _pw_dump_objects(timeout=timeout, env=env)
    return _pw_dump_node_sinks(data)


def _pw_metadata_sink_name(value):
    if isinstance(value, dict):
        name = value.get('name')
        return name.strip() if isinstance(name, str) else ''
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return ''
        try:
            parsed = json.loads(text)
        except Exception:
            parsed = None
        if isinstance(parsed, dict):
            name = parsed.get('name')
            if isinstance(name, str):
                return name.strip()
            return ''
        if isinstance(parsed, str):
            return parsed.strip()
        return text
    return ''


def pw_default_sink(env=None):
    """Default PipeWire sink node name from WirePlumber metadata, or None.

    Parses the real ``pw-dump`` WirePlumber ``default.audio.sink`` metadata
    whose value is ``{"name": "<node-name>"}`` (JSON string values are also
    accepted).  Any parse failure or invalid name returns ``None``.
    """
    data = _pw_dump_objects(timeout=2.0, env=env)
    if not isinstance(data, list):
        return None
    candidates = []
    for obj in data:
        if not isinstance(obj, dict):
            continue
        if obj.get('type') != 'PipeWire:Interface:Metadata':
            continue
        metadata = obj.get('metadata')
        if not isinstance(metadata, list):
            continue
        meta_props = obj.get('props') or {}
        meta_name = (str(meta_props.get('metadata.name', ''))
                     if isinstance(meta_props, dict) else '')
        for item in metadata:
            if not isinstance(item, dict):
                continue
            if item.get('key') != 'default.audio.sink':
                continue
            name = _pw_metadata_sink_name(item.get('value'))
            if name and _valid_pw_node_name(name):
                candidates.append((0 if meta_name == 'default' else 1, name))
    if not candidates:
        return None
    candidates.sort(key=lambda entry: entry[0])
    return candidates[0][1]


def pw_sink_node_id(sink_name):
    """PipeWire node id for a sink node name (delegates to node lookup)."""
    if not isinstance(sink_name, str) or not sink_name.strip():
        return None
    return pw_node_id_by_name(sink_name.strip())


def pw_sink_layout(sink_name, env=None):
    """Channel layout of a native PipeWire Audio/Sink node from ``pw-dump``."""
    name = str(sink_name or '').strip() if isinstance(sink_name, str) else ''
    if not name or not _valid_pw_node_name(name):
        return PwSinkLayout(node_name=name, channels=None,
                            channel_map=None, source='')
    data = _pw_dump_objects(timeout=2.0, env=env)
    if not isinstance(data, list):
        return PwSinkLayout(node_name=name, channels=None,
                            channel_map=None, source='')
    for obj in data:
        if not isinstance(obj, dict):
            continue
        if obj.get('type') != 'PipeWire:Interface:Node':
            continue
        info = obj.get('info') or {}
        props = info.get('props') or {}
        if not isinstance(props, dict):
            continue
        if str(props.get('media.class', '')) != 'Audio/Sink':
            continue
        if str(props.get('node.name', '')).strip() != name:
            continue
        return PwSinkLayout(
            node_name=name,
            channels=_parse_pw_audio_channels(props.get('audio.channels')),
            channel_map=_parse_pw_audio_position(props.get('audio.position')),
            source='pw-dump')
    return PwSinkLayout(node_name=name, channels=None,
                        channel_map=None, source='')


def _looks_like_dualsense(text):
    return _routing.looks_like_dualsense(text)


def is_virtual_mic_sink(name, *, active_names=(), virtual_names=()):
    """Return True for the runtime virtual microphone sink name."""
    return _routing.is_virtual_mic_sink(
        name, active_names=active_names, virtual_names=virtual_names)


def select_restore_default_sink(previous, virtual_name, available=()):
    """Pick a non-virtual sink to restore as default."""
    return _routing.select_restore_default_sink(
        previous, virtual_name, available)


def _endpoint_text(item):
    props = item.get('properties') or {}
    bits = [str(item.get('name', '')), str(item.get('description', ''))]
    for key in ('device.description', 'device.product.name',
                'device.name', 'alsa.card_name', 'alsa.long_card_name',
                'node.description', 'node.name', 'api.alsa.card.name',
                'device.vendor.id', 'device.product.id'):
        v = props.get(key)
        if v:
            bits.append(str(v))
    return ' '.join(bits)


def _list_dualsense_endpoints_pactl():
    result = {'cards': [], 'sinks': [], 'sources': []}
    for kind in ('cards', 'sinks', 'sources'):
        items = _pactl_json_items(kind, timeout=3.0)
        if not isinstance(items, list):
            raise AudioError(f'pactl list {kind} returned invalid data')
        for item in items:
            if not isinstance(item, dict):
                continue
            if not _looks_like_dualsense(_endpoint_text(item)):
                continue
            props = item.get('properties') or {}
            if not isinstance(props, dict):
                props = {}
            entry = {
                'index': item.get('index'),
                'name': item.get('name', ''),
                'description': item.get('description', '')
                               or props.get('device.description', ''),
                'properties': props,
            }
            if kind == 'sinks':
                entry['monitor'] = entry['name'] + '.monitor'
            elif kind == 'sources':
                entry['is_monitor'] = (
                    entry['name'].endswith('.monitor')
                    or str(props.get('device.class', '')) == 'monitor')
            result[kind].append(entry)
    return result


def _list_dualsense_endpoints_pwdump():
    result = {'cards': [], 'sinks': [], 'sources': []}
    rc, out, _ = _run_cmd(['pw-dump'], timeout=5.0)
    if rc != 0:
        raise AudioError(f'pw-dump failed: rc={rc}')
    try:
        data = json.loads(out)
    except Exception as exc:
        raise AudioError(f'cannot parse pw-dump JSON: {exc}') from exc
    for obj in data:
        otype = str(obj.get('type', ''))
        info = obj.get('info') or {}
        props = info.get('props') or {}
        name = str(props.get('node.name', ''))
        desc = str(props.get('node.description', '')
                   or props.get('device.description', ''))
        blob = ' '.join(str(props.get(k, '')) for k in (
            'node.name', 'node.description', 'device.description',
            'device.name', 'device.product.name', 'api.alsa.card.name',
            'device.vendor.id', 'device.product.id'))
        if not _looks_like_dualsense(blob):
            continue
        media_class = str(props.get('media.class', ''))
        if otype == 'PipeWire:Interface:Node':
            if media_class == 'Audio/Sink':
                result['sinks'].append({
                    'index': obj.get('id'), 'name': name,
                    'description': desc, 'properties': props,
                    'monitor': name + '.monitor' if name else ''})
            elif media_class == 'Audio/Source':
                result['sources'].append({
                    'index': obj.get('id'), 'name': name,
                    'description': desc, 'properties': props,
                    'is_monitor': name.endswith('.monitor')})
        elif otype in ('PipeWire:Interface:Device', 'PipeWire:Interface:Card'):
            result['cards'].append({
                'index': obj.get('id'), 'name': name or str(props.get('device.name', '')),
                'description': desc, 'properties': props})
    return result


def list_dualsense_endpoints(use_pw_dump_fallback=True):
    """List PipeWire/Pulse cards, sinks and sources matching DualSense.

    Returns {'cards': [...], 'sinks': [...], 'sources': [...]} where each
    entry includes the PipeWire node name (ready for MonitorTap / MicBridge).
    """
    try:
        return _list_dualsense_endpoints_pactl()
    except AudioError:
        if use_pw_dump_fallback:
            return _list_dualsense_endpoints_pwdump()
        raise


def find_dualsense_source(prefer_default=True):
    """Find the DualSense microphone source node name, or None."""
    candidates = []
    try:
        eps = list_dualsense_endpoints()
        for src in eps.get('sources', []):
            name = src.get('name', '')
            if not name or src.get('is_monitor') or name.endswith('.monitor'):
                continue
            if name.startswith('ds5-mic-dn'):
                continue
            candidates.append(name)
    except AudioError:
        pass
    if not candidates:
        rc, out, _ = _run_cmd(['pactl', 'list', 'short', 'sources'], timeout=2.0)
        if rc == 0:
            for line in out.splitlines():
                parts = line.split('\t')
                name = parts[1] if len(parts) >= 2 else ''
                if not name or name.endswith('.monitor') or name.startswith('ds5-mic-dn'):
                    continue
                low = (line + ' ' + name).lower()
                if 'dualsense' in low or 'controller' in low:
                    candidates.append(name)
    if not candidates:
        return None
    if prefer_default:
        rc, out, _ = _run_cmd(['pactl', 'get-default-source'], timeout=2.0)
        if rc == 0:
            default = out.strip().splitlines()[0].strip() if out.strip() else ''
            if default in candidates:
                return default
    return candidates[0]


_ALSA_CARD_PROP_KEYS = (
    'api.alsa.card',
    'api.alsa.pcm.card',
    'api.alsa.card.id',
    'api.alsa.pcm.card.id',
    'api.alsa.card.name',
    'api.alsa.pcm.card.name',
    'api.alsa.card.longname',
    'api.alsa.pcm.card.longname',
)

_ALSA_CARD_PATH_PREFIXES = (
    'hw', 'plughw', 'front', 'sysdefault', 'default', 'dmix', 'dsnoop',
    'plug',
)


def _normalize_card_text(value):
    return str(value).strip().strip('"').strip("'").lower()


def _card_identifiers(card):
    """Return (name-tokens, index-tokens) for a card dict/str/int."""
    names = set()
    indexes = set()

    def add_name(value):
        if value is None:
            return
        text = _normalize_card_text(value)
        if text:
            names.add(text)

    def add_index(value):
        if value is None or isinstance(value, bool):
            return
        try:
            number = int(str(value).strip())
        except (TypeError, ValueError):
            add_name(value)
            return
        indexes.add(number)

    if isinstance(card, dict):
        for key in ('id', 'name', 'longname'):
            add_name(card.get(key))
        add_index(card.get('index'))
    elif isinstance(card, bool):
        pass
    elif isinstance(card, int):
        add_index(card)
    elif card is not None:
        text = str(card).strip()
        if text:
            if text.lstrip('-').isdigit():
                add_index(text)
            else:
                add_name(text)
    return names, indexes


def _alsa_path_matches_card(path, names, indexes):
    if path is None:
        return False
    text = str(path).strip().strip('"').strip("'")
    if not text:
        return False
    if text.lower().startswith('card='):
        rest = text.split('=', 1)[1]
    else:
        if ':' not in text:
            return False
        prefix, rest = text.split(':', 1)
        if prefix.strip().lower() not in _ALSA_CARD_PATH_PREFIXES:
            return False
    card_spec = None
    for part in rest.split(','):
        part = part.strip()
        if not part:
            continue
        if '=' in part:
            key, value = part.split('=', 1)
            if key.strip().lower() == 'card':
                card_spec = value.strip()
                break
            continue
        if card_spec is None:
            card_spec = part
            break
    if not card_spec:
        return False
    key = _normalize_card_text(card_spec)
    if not key:
        return False
    if key in names:
        return True
    try:
        return int(key) in indexes
    except ValueError:
        return False


_STRONG_CARD_PROP_KEYS = (
    'api.alsa.card',
    'api.alsa.pcm.card',
    'api.alsa.card.id',
    'api.alsa.pcm.card.id',
    # PulseAudio's ALSA card properties (PulseAudio 15 uses these keys;
    # pipewire-pulse exposes both api.* and alsa.*).
    'alsa.card',
)

_WEAK_CARD_PROP_KEYS = (
    'api.alsa.card.name',
    'api.alsa.pcm.card.name',
    'api.alsa.card.longname',
    'api.alsa.pcm.card.longname',
    'alsa.card_name',
    'alsa.long_card_name',
)


def _card_value_matches(value, names, indexes):
    key = _normalize_card_text(value)
    if not key:
        return None
    if key in names:
        return True
    if key.lstrip('-').isdigit():
        try:
            return int(key) in indexes
        except ValueError:
            return False
    return False


def _pw_node_props_match_card(props, names, indexes):
    # Strong identifiers (card index / id / path) take precedence.  If any
    # strong identifier is present on the node, a mismatch must not fall
    # back to friendly-name matching (two DualSense cards share the same
    # product name; e.g. physical USB vs bridged virtual USB).
    strong_seen = False
    for prop in _STRONG_CARD_PROP_KEYS:
        value = props.get(prop)
        if value is None or str(value).strip() == '':
            continue
        strong_seen = True
        if _card_value_matches(value, names, indexes):
            return True
    path = props.get('api.alsa.path')
    if path is not None and str(path).strip() != '':
        strong_seen = True
        if _alsa_path_matches_card(path, names, indexes):
            return True
    if strong_seen:
        return False
    for prop in _WEAK_CARD_PROP_KEYS:
        value = props.get(prop)
        if value is None:
            continue
        if _card_value_matches(value, names, indexes):
            return True
    return False


def _parse_pw_cli_nodes(text):
    """Parse ``pw-cli ls Node`` output into [(id, props), ...]."""
    nodes = []
    current_id = None
    current_props = None
    for line in (text or '').splitlines():
        match = re.match(r'^\s*id\s+(\d+)\s*,\s*type\s+(\S+)', line)
        if match:
            if current_props is not None:
                nodes.append((current_id, current_props))
            current_id = int(match.group(1))
            node_type = match.group(2)
            current_props = {} if node_type.startswith(
                'PipeWire:Interface:Node') else None
            continue
        if current_props is None:
            continue
        match = re.match(r'^\s+([A-Za-z0-9_.:-]+)\s*=\s*(.*?)\s*$', line)
        if not match:
            continue
        key, value = match.group(1), match.group(2).strip()
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            value = value[1:-1].replace('\\"', '"').replace('\\\\', '\\')
        current_props[key] = value
    if current_props is not None:
        nodes.append((current_id, current_props))
    return nodes


def _pw_dump_objects(timeout=5.0, env=None):
    if env is None:
        rc, out, _ = _run_cmd(['pw-dump'], timeout=timeout)
    else:
        rc, out, _ = _run_cmd(['pw-dump'], timeout=timeout, env=env)
    if rc != 0:
        return None
    try:
        data = json.loads(out)
    except Exception:
        return None
    return data if isinstance(data, list) else None


def _pw_cli_nodes(timeout=5.0, env=None):
    if env is None:
        rc, out, _ = _run_cmd(['pw-cli', 'ls', 'Node'], timeout=timeout)
    else:
        rc, out, _ = _run_cmd(['pw-cli', 'ls', 'Node'], timeout=timeout, env=env)
    if rc != 0:
        return None
    return _parse_pw_cli_nodes(out)


def _parse_pw_cli_info_props(text):
    props = {}
    for line in (text or '').splitlines():
        match = re.match(
            r'^\s*\*?\s*([A-Za-z0-9_.:-]+)\s*=\s*(.*?)\s*$', line)
        if not match:
            continue
        key, value = match.group(1), match.group(2).strip()
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            value = value[1:-1].replace('\\"', '"').replace('\\\\', '\\')
        props[key] = value
    return props


def _pw_cli_info_props(node_id, timeout=5.0, env=None):
    try:
        wanted = str(int(node_id))
    except (TypeError, ValueError):
        return None
    if env is None:
        rc, out, _ = _run_cmd(['pw-cli', 'info', wanted], timeout=timeout)
    else:
        rc, out, _ = _run_cmd(['pw-cli', 'info', wanted], timeout=timeout,
                              env=env)
    if rc != 0:
        return None
    props = _parse_pw_cli_info_props(out)
    return props or None


def _pw_node_props_by_id(node_id, timeout=3.0, env=None):
    try:
        wanted = int(node_id)
    except (TypeError, ValueError):
        return None
    data = _pw_dump_objects(timeout=timeout, env=env)
    if data is not None:
        for obj in data:
            if not isinstance(obj, dict):
                continue
            try:
                oid = int(obj.get('id'))
            except (TypeError, ValueError):
                continue
            if oid != wanted:
                continue
            if obj.get('type') != 'PipeWire:Interface:Node':
                continue
            props = (obj.get('info') or {}).get('props') or {}
            if isinstance(props, dict):
                return props
    nodes = _pw_cli_nodes(timeout=timeout, env=env)
    if nodes is None:
        return None
    for nid, props in nodes:
        if nid == wanted:
            base = props if isinstance(props, dict) else {}
            full = _pw_cli_info_props(
                wanted, timeout=timeout, env=env)
            if full:
                merged = dict(base)
                merged.update(full)
                return merged
            return props
    return None


def _pw_node_props_by_name(name, timeout=3.0, env=None):
    if not name:
        return None
    node_id = pw_node_id_by_name(name, timeout=timeout, env=env)
    if node_id is None:
        return None
    props = _pw_node_props_by_id(node_id, timeout=timeout, env=env)
    if props is not None and str(props.get('node.name', name)) != name:
        return None
    return props


def _find_pw_node_for_card(card, media_class):
    names, indexes = _card_identifiers(card)
    if not names and not indexes:
        return None
    data = None
    rc, out, _ = _run_cmd(['pw-dump'], timeout=5.0)
    if rc == 0:
        try:
            parsed = json.loads(out)
            if isinstance(parsed, list):
                data = parsed
        except Exception:
            data = None
    if data is not None:
        for obj in data:
            if not isinstance(obj, dict):
                continue
            if obj.get('type') != 'PipeWire:Interface:Node':
                continue
            props = (obj.get('info') or {}).get('props') or {}
            if not isinstance(props, dict):
                continue
            if props.get('media.class') != media_class:
                continue
            if _pw_node_props_match_card(props, names, indexes):
                node_name = str(props.get('node.name', ''))
                if node_name and not node_name.startswith('-'):
                    return node_name
        return None
    nodes = _pw_cli_nodes(timeout=5.0)
    if nodes is None:
        return None
    candidates = []
    for node_id, props in nodes:
        if props.get('media.class') != media_class:
            continue
        path = str(props.get('object.path', ''))
        match = re.match(r'^alsa:acp:([^:]+):', path)
        if match and not props.get('api.alsa.card.id'):
            props = dict(props)
            props['api.alsa.card.id'] = match.group(1)
        if _pw_node_props_match_card(props, names, indexes):
            node_name = str(props.get('node.name', ''))
            if node_name and not node_name.startswith('-'):
                return node_name
        candidates.append((node_id, props))
    # ``pw-cli ls Node`` only shows a subset of properties; query the full
    # properties for matching media-class nodes before giving up.
    for node_id, props in candidates:
        full = _pw_cli_info_props(node_id, timeout=5.0)
        if not full:
            continue
        merged = dict(props)
        merged.update(full)
        if _pw_node_props_match_card(merged, names, indexes):
            node_name = str(merged.get('node.name', ''))
            if node_name and not node_name.startswith('-'):
                return node_name
    return None


def find_source_for_card(card):
    """PipeWire source node name for an ALSA card (dict, id or index)."""
    return _find_pw_node_for_card(card, 'Audio/Source')


def _pactl_text_items(kind, text):
    """Parse ``pactl list sinks/sources`` text output into item dicts."""
    items = []
    current = None
    in_props = False
    for raw in (text or '').splitlines():
        if not raw.strip():
            if current is not None and not in_props:
                continue
            in_props = False
            continue
        if not raw.startswith(('\t', ' ')):
            if current is not None:
                items.append(current)
            current = {
                'name': '', 'description': '', 'properties': {},
                'channel_map': '', 'sample_specification': '',
                'owner_module': None, 'mute': False,
            }
            in_props = False
            match = re.search(r'#(\d+)', raw)
            if match:
                current['index'] = int(match.group(1))
            continue
        if current is None:
            continue
        if in_props:
            if raw.startswith('\t\t') or raw.startswith('    '):
                match = re.match(
                    r'^\s+([A-Za-z0-9_.:-]+)\s*=\s*"(.*)"\s*$', raw)
                if match:
                    current['properties'][match.group(1)] = (
                        match.group(2).replace('\\\\', '\\').replace('\\"', '"'))
                continue
            in_props = False
        line = raw.strip()
        if line == 'Properties:':
            in_props = True
            continue
        if ':' not in line:
            continue
        key, value = line.split(':', 1)
        key = key.strip().lower()
        value = value.strip()
        if key == 'name':
            current['name'] = value
        elif key == 'description':
            current['description'] = value
        elif key == 'owner module':
            try:
                current['owner_module'] = int(value)
            except ValueError:
                current['owner_module'] = None
        elif key == 'channel map':
            current['channel_map'] = value
        elif key == 'sample specification':
            current['sample_specification'] = value
        elif key == 'mute':
            current['mute'] = value.lower() in ('yes', 'true', '1')
        elif key == 'sink':
            try:
                current['sink'] = int(value)
            except ValueError:
                pass
        elif key == 'source':
            try:
                current['source'] = int(value)
            except ValueError:
                pass
        elif key == 'client':
            try:
                current['client'] = int(value)
            except ValueError:
                pass
        elif key == 'volume':
            volume = {}
            for chan, pct in re.findall(
                    r'([A-Za-z0-9_-]+):\s*\d+\s*/\s*(\d+)%', value):
                volume[chan] = {'value_percent': f'{pct}%'}
            if volume:
                current['volume'] = volume
    if current is not None:
        items.append(current)
    return items


def _pactl_json_items(kind, timeout=3.0, env=None):
    if env is None:
        env = host_env()
    else:
        env = dict(env)
        env.setdefault('LC_ALL', 'C')
    rc, out, _ = _run_cmd(['pactl', '-f', 'json', 'list', kind],
                          timeout=timeout, env=env)
    if rc == 0:
        try:
            data = json.loads(out)
            if isinstance(data, list):
                return data
        except Exception:
            pass
    # Older PulseAudio / non-C locales may reject -f json or emit invalid
    # JSON; fall back to the stable text format (LC_ALL=C in host_env).
    rc, out, _ = _run_cmd(['pactl', 'list', kind],
                          timeout=timeout + 1.0, env=env)
    if rc != 0:
        raise AudioError(f'pactl list {kind} failed (rc={rc})')
    return _pactl_text_items(kind, out)


def _is_our_virtual_sink_name(name):
    return is_virtual_mic_sink(name)


def _pulse_endpoint_is_source_monitor(name, props):
    return (str(name).endswith('.monitor')
            or str(props.get('device.class', '')) == 'monitor')


def _find_pulse_endpoint_for_card(card, kind, source=False):
    try:
        items = _pactl_json_items(kind)
    except AudioError:
        return None
    names, indexes = _card_identifiers(card) if card is not None else (set(), set())
    matched = []
    text_matches = []
    for item in items:
        name = str(item.get('name', ''))
        if not name or _is_our_virtual_sink_name(name):
            continue
        props = item.get('properties') or {}
        if source and _pulse_endpoint_is_source_monitor(name, props):
            continue
        if (names or indexes) and _pw_node_props_match_card(props, names, indexes):
            matched.append(name)
            continue
        if _looks_like_dualsense(_endpoint_text(item)):
            text_matches.append(name)
    matched = list(dict.fromkeys(matched))
    if len(matched) == 1:
        return matched[0]
    if len(matched) > 1:
        return None
    text_matches = list(dict.fromkeys(text_matches))
    if len(text_matches) == 1:
        return text_matches[0]
    return None


def find_pulse_sink_for_card(card):
    """Pulse protocol sink name for an ALSA card (PulseAudio/pipewire-pulse)."""
    return _find_pulse_endpoint_for_card(card, 'sinks', source=False)


def find_pulse_source_for_card(card):
    """Pulse protocol source name for an ALSA card (PulseAudio/pipewire-pulse)."""
    return _find_pulse_endpoint_for_card(card, 'sources', source=True)


def pulse_sink_channels(sink_name, default=2):
    """Channel count advertised by a Pulse sink (falls back to *default*)."""
    try:
        items = _pactl_json_items('sinks')
    except AudioError:
        return default
    for item in items:
        if str(item.get('name', '')) != sink_name:
            continue
        channel_map = item.get('channel_map')
        if isinstance(channel_map, str) and channel_map.strip():
            parts = [p.strip() for p in channel_map.split(',') if p.strip()]
            if parts:
                return len(parts)
        props = item.get('properties') or {}
        try:
            count = int(str(props.get('audio.channels', '')).strip())
            if count > 0:
                return count
        except ValueError:
            pass
        spec = str(item.get('sample_specification')
                   or item.get('sample_spec') or '')
        match = re.search(r'(\d+)ch', spec)
        if match:
            return int(match.group(1))
        return default
    return default


# ---------------------------------------------------------------------------
# MonitorTap
# ---------------------------------------------------------------------------

DEFAULT_4CH_CHANNEL_MAP = _routing.DEFAULT_4CH_CHANNEL_MAP

MonitorPlan = _routing.MonitorPlan


def resolve_monitor_plan(sink=None, default_sink=None, sink_channels=None):
    """Shared monitor target/channel resolution for backend and engine."""
    try:
        return _routing.resolve_monitor_plan(
            sink, default_sink, sink_channels)
    except _routing.MonitorPlanError as exc:
        raise AudioError(str(exc)) from exc


class MonitorTap:
    """Capture system/game monitor audio via parec (with pw-cat fallback)."""

    # Without an explicit map PulseAudio remixes 4-channel monitors into a
    # different channel order (FR lands on ch2, RL on ch3, RR is dropped),
    # which breaks ch0/1 isolation from the haptic channels.
    DEFAULT_CHANNEL_MAPS = {
        4: DEFAULT_4CH_CHANNEL_MAP,
    }
    _PW_CHANNEL_NAMES = {
        'front-left': 'FL', 'front-right': 'FR', 'front-center': 'FC',
        'lfe': 'LFE', 'rear-left': 'RL', 'rear-right': 'RR',
        'side-left': 'SL', 'side-right': 'SR', 'mono': 'MONO',
    }

    def __init__(self, sink=None, source=None, rate=48000, channels=2,
                 backend='auto', fallback=True, channel_map=None,
                 latency_ms=AUDIO_LATENCY_MS,
                 process_time_ms=AUDIO_PROCESS_TIME_MS,
                 pure_pipewire=False):
        if source and sink:
            raise ValueError('pass either sink or source, not both')
        self.sink = sink
        self.rate = int(rate)
        self.channels = int(channels)
        self.backend = backend
        self.fallback = bool(fallback)
        self.pure_pipewire = bool(pure_pipewire)
        if isinstance(latency_ms, bool) or not isinstance(latency_ms, int) \
                or latency_ms <= 0:
            raise ValueError(
                f'latency_ms must be a positive integer, got {latency_ms!r}')
        if isinstance(process_time_ms, bool) \
                or not isinstance(process_time_ms, int) \
                or process_time_ms < 1:
            raise ValueError(
                'process_time_ms must be a positive integer, '
                f'got {process_time_ms!r}')
        self.latency_ms = latency_ms
        self.process_time_ms = min(process_time_ms, latency_ms)
        self._telemetry = None
        if channel_map is None:
            channel_map = self.DEFAULT_CHANNEL_MAPS.get(self.channels)
        self.channel_map = channel_map
        if source:
            self.source = source
        elif sink:
            if self.pure_pipewire:
                # Pure PipeWire targets are node names, never Pulse-style
                # monitor source names.
                self.source = sink
            else:
                self.source = (
                    sink if sink.endswith('.monitor')
                    else sink + '.monitor')
        else:
            self.source = None
        self.capture_mode = None
        self.target = None
        self._proc = None
        self._out_fd = None
        self._buf = bytearray()
        self._active_backend = None
        self._last_error = None
        self._starting = False
        self._start_token = None
        self._lock = threading.RLock()

    @property
    def active(self):
        with self._lock:
            proc = self._proc
            return proc is not None and proc.poll() is None

    def set_telemetry(self, telemetry):
        """Attach (or detach with ``None``) a latency telemetry collector."""
        self._telemetry = telemetry
        return self

    def _spawn_parec(self, source, env=None):
        cmd = [
            'parec', '--raw', '--format=float32le',
            f'--rate={self.rate}', f'--channels={self.channels}',
        ]
        if self.channel_map:
            cmd.append(f'--channel-map={self.channel_map}')
        cmd += [
            f'--device={source}',
            f'--latency-msec={self.latency_ms}',
            f'--process-time-msec={self.process_time_ms}',
        ]
        return subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0,
            env=host_env() if env is None else env)

    def _spawn_pwcat(self, source, env=None):
        cmd = [
            'pw-cat', '--record', '--raw', '--format=f32',
            f'--rate={self.rate}', f'--channels={self.channels}',
        ]
        if self.channel_map:
            names = [self._PW_CHANNEL_NAMES.get(n.strip(), n.strip())
                     for n in self.channel_map.split(',')]
            cmd.append(f'--channel-map={",".join(names)}')
        if self.pure_pipewire:
            # Pure PipeWire monitor capture: target is already a PipeWire
            # node name and must be captured from the sink node directly.
            cmd += [
                f'--latency={self.latency_ms}ms',
                '-P', 'stream.capture.sink=true',
                f'--target={source}', '-',
            ]
        else:
            cmd += [f'--latency={self.latency_ms}ms', f'--target={source}', '-']
        return subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0,
            env=host_env() if env is None else env)

    def _start_cancelled(self, token):
        with self._lock:
            return self._start_token is not token

    def _release_start(self, token):
        with self._lock:
            if self._start_token is token:
                self._start_token = None
                self._starting = False

    def _setup_proc(self, proc, backend, token=None):
        try:
            if proc.stdout is None:
                raise AudioError('monitor process has no stdout')
            out_fd = proc.stdout.fileno()
            os.set_blocking(out_fd, False)
        except Exception:
            self._terminate_and_reap(proc)
            raise
        with self._lock:
            if token is not None and self._start_token is not token:
                installed = False
            else:
                self._proc = proc
                self._out_fd = out_fd
                self._active_backend = backend
                self._buf.clear()
                installed = True
        if not installed:
            # A concurrent close()/replacement cancelled this start; dispose
            # of the uninstalled process without touching the live state.
            self._terminate_and_reap(proc)
            return False
        return True

    def _terminate_and_reap(self, proc):
        """Close a failed/closed subprocess's pipes and reap it."""
        if proc is None:
            return
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except Exception:
            pass
        try:
            if proc.poll() is None:
                proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=0.5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=0.5)
            except Exception:
                pass

    def start(self):
        with self._lock:
            if self._proc is not None or self._starting:
                return self
            self._starting = True
            token = object()
            self._start_token = token
            source = self.source
        try:
            if not source:
                source = resolve_monitor_source(sink=self.sink)
                with self._lock:
                    if self._start_token is token:
                        self.source = source
            if self._start_cancelled(token):
                return self
            errors = []
            use_parec = self.backend in ('auto', 'parec')
            use_pwcat = self.backend in ('auto', 'pwcat', 'pw-cat')
            if use_parec:
                try:
                    proc = self._spawn_parec(source)
                except (FileNotFoundError, OSError) as exc:
                    errors.append(f'parec: {exc}')
                    proc = None
                if self._start_cancelled(token):
                    if proc is not None:
                        self._terminate_and_reap(proc)
                    return self
                if proc is not None:
                    # Give parec a brief moment to fail fast on a bad device.
                    time.sleep(0.05)
                    if self._start_cancelled(token):
                        self._terminate_and_reap(proc)
                        return self
                    rc = proc.poll()
                    if rc is None:
                        try:
                            if self._setup_proc(proc, 'parec', token=token):
                                return self
                        except Exception as exc:
                            errors.append(f'parec: {exc}')
                        if self._start_cancelled(token):
                            return self
                    else:
                        errors.append(f'parec exited with rc={rc}')
                        self._terminate_and_reap(proc)
                    if self._start_cancelled(token):
                        return self
                    if self.backend == 'parec':
                        raise AudioError(
                            f'MonitorTap: parec failed for {source}: '
                            f'{"; ".join(errors)}')
            if use_pwcat:
                if self._start_cancelled(token):
                    return self
                if not pw_cat_supports_raw():
                    errors.append(
                        'pw-cat: --raw/--properties not supported '
                        '(PipeWire too old; need parec from pulseaudio-utils)')
                    use_pwcat = False
            if use_pwcat:
                if self._start_cancelled(token):
                    return self
                try:
                    proc = self._spawn_pwcat(source)
                except (FileNotFoundError, OSError) as exc:
                    errors.append(f'pw-cat: {exc}')
                    proc = None
                if self._start_cancelled(token):
                    if proc is not None:
                        self._terminate_and_reap(proc)
                    return self
                if proc is not None:
                    time.sleep(0.05)
                    if self._start_cancelled(token):
                        self._terminate_and_reap(proc)
                        return self
                    rc = proc.poll()
                    if rc is None:
                        try:
                            if self._setup_proc(proc, 'pwcat', token=token):
                                return self
                        except Exception as exc:
                            errors.append(f'pw-cat: {exc}')
                        if self._start_cancelled(token):
                            return self
                    else:
                        errors.append(f'pw-cat exited with rc={rc}')
                        self._terminate_and_reap(proc)
            if self._start_cancelled(token):
                return self
            self._last_error = '; '.join(errors) if errors else 'no capture backend'
            raise AudioError(
                f'MonitorTap: cannot capture monitor source {source}: '
                f'{self._last_error}')
        finally:
            self._release_start(token)

    def _maybe_fallback(self):
        with self._lock:
            if self._starting:
                return False
            if not (self._active_backend == 'parec' and self.fallback
                    and self.backend == 'auto' and self.source):
                return False
            old_proc = self._proc
            if (old_proc is None or old_proc.poll() is None
                    or self._buf):
                return False
            self._starting = True
            token = object()
            self._start_token = token
            source = self.source
        try:
            if self._start_cancelled(token):
                return False
            if not pw_cat_supports_raw():
                return False
            if self._start_cancelled(token):
                return False
            new_proc = None
            try:
                new_proc = self._spawn_pwcat(source)
                time.sleep(0.02)
                if self._start_cancelled(token):
                    self._terminate_and_reap(new_proc)
                    new_proc = None
                    return False
                with self._lock:
                    still_current = (self._proc is old_proc
                                     and self._start_token is token)
                if not still_current:
                    self._terminate_and_reap(new_proc)
                    new_proc = None
                    return False
                if new_proc.poll() is None:
                    self._close_proc()
                    try:
                        if self._setup_proc(new_proc, 'pwcat', token=token):
                            new_proc = None
                            return True
                    except Exception as exc:
                        # _setup_proc already reaped the failed process and
                        # left _proc/_out_fd detached.
                        new_proc = None
                        with self._lock:
                            if self._start_token is token:
                                self._last_error = (
                                    f'pw-cat setup failed: {exc}')
                        return False
                    # _setup_proc returned False because a concurrent
                    # close()/replacement cancelled this attempt; it already
                    # reaped new_proc.
                    new_proc = None
                    return False
            except Exception as exc:
                with self._lock:
                    if self._start_token is token:
                        self._last_error = (
                            f'pw-cat fallback failed: {exc}')
            if new_proc is not None:
                try:
                    if new_proc.poll() is not None:
                        new_proc.kill()
                except Exception:
                    pass
                self._terminate_and_reap(new_proc)
                new_proc = None
            return False
        finally:
            self._release_start(token)

    def read(self, n_frames, timeout=0.1):
        """Read n_frames of float32 stereo (n, 2); zero-pads on timeout."""
        n_frames = int(n_frames)
        if n_frames <= 0:
            return np.zeros((0, self.channels), dtype=np.float32)
        with self._lock:
            if self._proc is None:
                raise AudioError('MonitorTap is not started; call start() first')
        frame_bytes = self.channels * 4
        need = n_frames * frame_bytes
        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        while True:
            with self._lock:
                if len(self._buf) >= need:
                    break
                proc = self._proc
                fd = self._out_fd
                if proc is None or fd is None:
                    break
                if deadline is None:
                    wait = 0.1
                else:
                    wait = deadline - time.monotonic()
                    if wait < 0:
                        wait = 0.0
            # Bound each select so a concurrent close() can make progress even
            # when timeout=None (indefinite wait semantics stay intact).
            select_wait = min(wait, 0.1)
            try:
                ready, _, _ = select.select([fd], [], [], select_wait)
            except (OSError, ValueError):
                break
            fallback = False
            with self._lock:
                if self._proc is not proc or self._out_fd != fd:
                    if self._proc is None:
                        break
                    continue
                if not ready:
                    if proc.poll() is not None:
                        fallback = True
                    elif deadline is not None and time.monotonic() >= deadline:
                        break
                    else:
                        continue
                else:
                    try:
                        chunk = os.read(fd, 4096)
                    except BlockingIOError:
                        continue
                    except OSError:
                        break
                    if not chunk:
                        fallback = True
                    else:
                        self._buf.extend(chunk)
                        # Bound backlog so a stalled consumer cannot
                        # accumulate stale system-audio blocks; drop whole
                        # oldest frames.
                        max_backlog = max(need * 4, frame_bytes)
                        if len(self._buf) > max_backlog:
                            excess = len(self._buf) - max_backlog
                            drop = (((excess + frame_bytes - 1)
                                     // frame_bytes) * frame_bytes)
                            del self._buf[:drop]
                        if (deadline is not None
                                and time.monotonic() >= deadline
                                and len(self._buf) >= need):
                            break
                        continue
            if fallback:
                # Spawn/reap the fallback process without holding self._lock
                # so close() and status readers can make progress.
                if self._maybe_fallback():
                    continue
                with self._lock:
                    if self._proc is not proc and self._proc is not None:
                        continue
                break
        with self._lock:
            avail = min(n_frames, len(self._buf) // frame_bytes)
            take = avail * frame_bytes
            raw = bytes(self._buf[:take])
            del self._buf[:take]
        telemetry = self._telemetry
        if (telemetry is not None and getattr(telemetry, 'enabled', False)
                and avail < n_frames):
            telemetry.record_monitor(
                underrun_block=True, short_samples=n_frames - avail)
        if avail:
            frames = np.frombuffer(raw, dtype='<f4').reshape(avail, self.channels)
            frames = frames.astype(np.float32, copy=True)
        else:
            frames = np.zeros((0, self.channels), dtype=np.float32)
        if avail < n_frames:
            pad = np.zeros((n_frames - avail, self.channels), dtype=np.float32)
            frames = np.concatenate((frames, pad), axis=0) if avail else pad
        return frames

    def _close_proc(self):
        with self._lock:
            proc = self._proc
            self._proc = None
            self._out_fd = None
            self._active_backend = None
        if proc is None:
            return
        self._terminate_and_reap(proc)

    def close(self):
        with self._lock:
            # Cancel any in-flight start/fallback without waiting for its
            # blocking spawn/reap work; it observes the token change and
            # disposes of its own uninstalled process.
            self._start_token = None
            self._starting = False
            proc = self._proc
            self._proc = None
            self._out_fd = None
            self._active_backend = None
            self._buf.clear()
        if proc is not None:
            self._terminate_and_reap(proc)

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


# ---------------------------------------------------------------------------
# PipeWire runtime virtual sink helpers (used by MicBridge)
# ---------------------------------------------------------------------------

def pw_node_id_by_name(name, timeout=3.0, env=None):
    """Find a PipeWire global node id by node.name (via pw-cli ls Node)."""
    rc, out, _ = _run_cmd(['pw-cli', 'ls', 'Node'], timeout=timeout, env=env)
    if rc == 0 and out:
        cur_id = None
        for line in out.splitlines():
            m = re.match(r'^\s*id\s+(\d+)\s*,', line)
            if m:
                cur_id = int(m.group(1))
                continue
            m = re.search(r'node\.name\s*=\s*"([^"]*)"', line)
            if m and cur_id is not None and m.group(1) == name:
                return cur_id
    # Fallback: pw-dump JSON (slower but authoritative).
    rc, out, _ = _run_cmd(['pw-dump'], timeout=timeout + 2.0, env=env)
    if rc == 0:
        try:
            data = json.loads(out)
            for obj in data:
                props = (obj.get('info') or {}).get('props') or {}
                if props.get('node.name') == name:
                    return int(obj.get('id')) if obj.get('id') is not None else None
        except Exception:
            pass
    return None


def _pw_node_is_managed_null_sink(name, node_id, description=None,
                                  timeout=3.0, env=None):
    """Whether an existing PipeWire node is a stale sink created by this app."""
    props = _pw_node_props_by_id(node_id, timeout=timeout, env=env)
    if not isinstance(props, dict) or not props:
        return False
    if str(props.get('node.name', '')) != name:
        return False
    media_class = str(props.get('media.class', ''))
    factory = str(props.get('factory.name', ''))
    if media_class and media_class != 'Audio/Sink':
        return False
    if factory and factory != 'support.null-audio-sink':
        return False
    if not media_class and not factory:
        return False
    # A pulse module null sink must be unloaded through pactl, not destroyed
    # as a raw PipeWire node.
    if props.get('pulse.module.id') or props.get('module.id'):
        return False
    if str(props.get('application.name', '')).lower() in (
            APP_NAME, LEGACY_APP_NAME):
        return True
    safe_desc = _sanitize_virtual_sink_description(description)
    node_desc = str(props.get('node.description', ''))
    if safe_desc and node_desc == safe_desc:
        return True
    if (not safe_desc and is_virtual_mic_sink(name)
            and factory == 'support.null-audio-sink'
            and media_class == 'Audio/Sink'):
        return True
    return False


def pw_node_is_managed_null_sink(name, node_id, description=None,
                                 timeout=3.0, env=None):
    """Public seam preserving patches to the legacy private helper."""
    return _pw_node_is_managed_null_sink(
        name, node_id, description=description, timeout=timeout, env=env)


def _valid_pulse_module_id(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        module_id = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    if module_id <= 0 or module_id >= 0xFFFFFFFF:
        return None
    return module_id


def _module_argument_sink_name(argument):
    text = str(argument or '')
    match = re.search(
        r'(?:^|\s)sink_name=(?:"([^"]*)"|\'([^\']*)\'|([^\s]+))',
        text)
    if not match:
        return None
    for group in match.groups():
        if group is not None:
            return group
    return None


def _parse_short_modules(text):
    entries = []
    for line in (text or '').splitlines():
        if not line.strip():
            continue
        parts = line.split('\t')
        if len(parts) < 2:
            match = re.match(r'^\s*(\d+)\s+(\S+)(?:\s+(.*))?$', line)
            if not match:
                continue
            parts = [match.group(1), match.group(2), match.group(3) or '']
        try:
            index = int(parts[0].strip())
        except (TypeError, ValueError):
            continue
        if index <= 0:
            continue
        name = parts[1].strip()
        argument = parts[2].strip() if len(parts) >= 3 else ''
        entries.append({'index': index, 'name': name,
                        'argument': argument})
    return entries


def _pulse_module_entries(env=None):
    """Return pactl module entries with usable module ids.

    Prefers JSON (PulseAudio), then falls back to the text listing because
    pipewire-pulse's JSON module objects do not carry the Pulse module id.
    """
    rc, out, _ = _run_cmd(['pactl', '-f', 'json', 'list', 'modules'],
                          timeout=2.0, env=env)
    if rc == 0:
        try:
            data = json.loads(out)
        except Exception:
            data = None
        if isinstance(data, list):
            entries = []
            for item in data:
                if not isinstance(item, dict):
                    continue
                module = item.get('module')
                if not isinstance(module, dict):
                    module = {}
                raw_index = item.get('index')
                if raw_index is None:
                    raw_index = module.get('index')
                index = None
                if raw_index is not None and not isinstance(raw_index, bool):
                    try:
                        parsed = int(str(raw_index).strip())
                        if parsed > 0:
                            index = parsed
                    except (TypeError, ValueError):
                        pass
                name = str(item.get('name') or module.get('name') or '')
                argument = item.get('argument')
                if argument is None:
                    argument = item.get('args', module.get('argument', ''))
                if index is not None or name:
                    entries.append({'index': index, 'name': name,
                                    'argument': str(argument or '')})
            if any(entry['index'] is not None for entry in entries):
                return entries
    rc, out, _ = _run_cmd(['pactl', 'list', 'short', 'modules'],
                          timeout=2.0, env=env)
    if rc == 0:
        entries = _parse_short_modules(out)
        if entries:
            return entries
    rc, out, _ = _run_cmd(['pactl', 'list', 'modules'],
                          timeout=2.0, env=env)
    if rc != 0:
        return []
    entries = []
    current = None
    for line in (out or '').splitlines():
        match = re.match(r'^\s*Module\s+#(\d+)\s*$', line)
        if match:
            if current is not None and current.get('name'):
                entries.append(current)
            current = {'index': int(match.group(1)), 'name': '',
                       'argument': ''}
            continue
        if current is None:
            continue
        stripped = line.strip()
        if stripped.lower().startswith('name:'):
            current['name'] = stripped.split(':', 1)[1].strip()
        elif stripped.lower().startswith('argument:'):
            current['argument'] = stripped.split(':', 1)[1].strip()
    if current is not None and current.get('name'):
        entries.append(current)
    return entries


def _pulse_null_sink_module_id_from_list(sink_name, env=None):
    for entry in _pulse_module_entries(env=env):
        if entry.get('index') is None:
            continue
        if entry.get('name') != 'module-null-sink':
            continue
        if _module_argument_sink_name(entry.get('argument')) == sink_name:
            return int(entry['index'])
    return None


def _pulse_module_id_for_sink(sink_name, env=None):
    try:
        items = _pactl_json_items('sinks', env=env)
    except AudioError:
        return None
    for item in items:
        if not isinstance(item, dict):
            continue
        if str(item.get('name', '')) != sink_name:
            continue
        props = item.get('properties') or {}
        if not isinstance(props, dict):
            props = {}
        candidates = [item.get('owner_module'),
                      props.get('pulse.module.id')]
        for value in candidates:
            module_id = _valid_pulse_module_id(value)
            if module_id is not None:
                return module_id
        # pipewire-pulse reports owner_module=4294967295 and may omit
        # pulse.module.id; identify our null sink module from modules list.
        module_id = _pulse_null_sink_module_id_from_list(sink_name, env=env)
        if module_id is not None:
            return module_id
    return None


def _pulse_module_is_null_sink(module_id, sink_name, env=None):
    module_id = _valid_pulse_module_id(module_id)
    if module_id is None:
        return False
    for entry in _pulse_module_entries(env=env):
        if entry.get('index') != module_id:
            continue
        return (entry.get('name') == 'module-null-sink'
                and _module_argument_sink_name(entry.get('argument'))
                == sink_name)
    return False


def _pulse_short_list_has(kind, name, env=None):
    rc, out, _ = _run_cmd(['pactl', 'list', 'short', kind],
                          timeout=1.0, env=env)
    if rc != 0:
        return False
    for line in out.splitlines():
        parts = line.split('\t')
        if len(parts) >= 2 and parts[1] == name:
            return True
    return False


class PulseVirtualSink:
    """Handle for a PulseAudio/pipewire-pulse null sink module."""

    def __init__(self, name, module_id, env=None):
        name = validate_virtual_sink_name(name)
        try:
            module_id = int(module_id)
        except (TypeError, ValueError) as exc:
            raise AudioError(
                f'invalid PulseAudio module id: {module_id!r}') from exc
        if module_id < 0 or module_id > 0x7FFFFFFF:
            raise AudioError(f'invalid PulseAudio module id: {module_id}')
        env = sanitize_audio_env(env)
        self.name = name
        self.module_id = module_id
        self._env = env
        self._closed = False

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            if _pulse_module_is_null_sink(self.module_id, self.name,
                                           env=self._env):
                _run_cmd(['pactl', 'unload-module', str(int(self.module_id))],
                         timeout=2.0, env=self._env)
        except Exception:
            pass


class PipeWireVirtualSink:
    """Handle for a native PipeWire runtime null sink node."""

    def __init__(self, name, node_id):
        name = validate_virtual_sink_name(name)
        try:
            node_id = int(node_id)
        except (TypeError, ValueError) as exc:
            raise AudioError(
                f'invalid PipeWire node id: {node_id!r}') from exc
        if node_id < 0 or node_id > 0x7FFFFFFF:
            raise AudioError(f'invalid PipeWire node id: {node_id}')
        self.name = name
        self.node_id = node_id
        self._closed = False

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            if _pw_node_is_managed_null_sink(self.name, self.node_id):
                destroy_pw_node(self.node_id)
        except Exception:
            pass


def create_pulse_null_sink(name, description=None, channels=2, timeout=3.0,
                           env=None):
    """Create a Pulse null sink via module-null-sink.

    Works with both PulseAudio and pipewire-pulse (no pw-cli/pw-dump needed).
    Returns a handle whose close() unloads the module.
    """
    validate_virtual_sink_name(name)
    channels = validate_virtual_sink_spec(name, channels)
    # Remove a stale sink/module with the same name left by an unclean exit.
    stale_module = _pulse_module_id_for_sink(name, env=env)
    if stale_module is not None:
        if not _pulse_module_is_null_sink(stale_module, name, env=env):
            raise AudioError(
                f'virtual sink name {name} is already used by another module')
        _run_cmd(['pactl', 'unload-module', str(stale_module)],
                 timeout=min(timeout, 2.0), env=env)
        stale_deadline = time.monotonic() + min(1.0, timeout)
        while time.monotonic() < stale_deadline:
            if not _pulse_short_list_has('sinks', name, env=env):
                break
            time.sleep(0.05)

    args = f'sink_name={name} rate=48000 channels={channels}'
    if channels == 2:
        args += ' channel_map=front-left,front-right'
    if description:
        safe_desc = _sanitize_virtual_sink_description(description)
        if safe_desc:
            args += f' sink_properties=device.description={safe_desc}'
    rc, out, err = _run_cmd(
        ['pactl', 'load-module', 'module-null-sink', args],
        timeout=timeout + 2.0, env=env)
    if rc != 0:
        raise PulseNullSinkUnavailable(
            f'pactl load-module module-null-sink failed (rc={rc}): '
            f'{(err or out).strip()}')
    match = re.search(r'\b(\d+)\b', out or '')
    if not match:
        raise PulseNullSinkUnavailable(
            f'pactl load-module did not return a module id: {out!r}')
    module_id = int(match.group(1))

    monitor = name + '.monitor'
    deadline = time.monotonic() + timeout
    ready = False
    while time.monotonic() < deadline:
        if (_pulse_short_list_has('sinks', name, env=env)
                and _pulse_short_list_has('sources', monitor, env=env)):
            ready = True
            break
        time.sleep(0.05)
    if not ready:
        _run_cmd(['pactl', 'unload-module', str(module_id)], timeout=2.0,
                 env=env)
        raise PulseNullSinkUnavailable(
            f'virtual sink {name} did not appear in PulseAudio/PipeWire')
    return PulseVirtualSink(name, module_id, env=env)


def create_null_sink(name, description=None, channels=2, timeout=3.0,
                     env=None, confirm_sink=True):
    """Create a runtime PipeWire null Audio/Sink and return its node id.

    Uses pw-cli create-node adapter with a null-audio-sink factory and
    object.linger=true so the node survives the pw-cli client disconnecting.
    """
    name = validate_virtual_sink_name(name)
    channels = validate_virtual_sink_spec(name, channels)
    # Remove a stale node with the exact same name first, but never destroy
    # a node owned by another application.
    existing = pw_node_id_by_name(name, timeout=timeout, env=env)
    if existing is not None:
        if not _pw_node_is_managed_null_sink(
                name, existing, description=description,
                timeout=timeout, env=env):
            raise AudioError(f'virtual sink name {name} is already in use')
        destroy_pw_node(existing, timeout=timeout, env=env)

    desc_part = ''
    if description:
        safe_desc = _sanitize_virtual_sink_description(description)
        if safe_desc:
            desc_part = f' node.description="{safe_desc}"'
    position = _virtual_sink_position(channels)
    props = (
        '{ factory.name=support.null-audio-sink '
        f'node.name={name} '
        f'application.name={APP_NAME} '
        'media.class=Audio/Sink '
        f'audio.position=[{position}]'
        f'{desc_part} '
        'object.linger=true }'
    )
    try:
        p = subprocess.run(['pw-cli', 'create-node', 'adapter', props],
                           text=True, errors='replace', capture_output=True,
                           timeout=timeout + 2.0,
                           env=host_env() if env is None else env)
    except FileNotFoundError as exc:
        raise AudioError('pw-cli not found; cannot create virtual sink') from exc
    except subprocess.TimeoutExpired as exc:
        raise AudioError('pw-cli timed out creating virtual sink') from exc
    if p.returncode != 0:
        raise AudioError(
            f'pw-cli create-node failed (rc={p.returncode}): '
            f'{(p.stderr or p.stdout).strip()}')

    deadline = time.monotonic() + timeout
    node_id = None
    sink_listed = False
    while time.monotonic() < deadline:
        node_id = pw_node_id_by_name(name, timeout=1.0, env=env)
        if node_id is not None:
            if not confirm_sink:
                sink_listed = True
                break
            rc, out, _ = _run_cmd(['pactl', 'list', 'short', 'sinks'],
                                  timeout=1.0, env=env)
            if rc == 0 and any(
                    len(line.split('\t')) >= 2 and line.split('\t')[1] == name
                    for line in out.splitlines()):
                sink_listed = True
                break
        time.sleep(0.05)
    if node_id is None or not sink_listed:
        if node_id is not None:
            destroy_pw_node(node_id, timeout=timeout, env=env)
        raise AudioError(
            f'virtual sink {name} did not appear in PipeWire/Pulse '
            f'(node_id={node_id})')
    return node_id


def destroy_pw_node(node_id, timeout=3.0, env=None):
    if node_id is None:
        return False
    try:
        subprocess.run(['pw-cli', 'destroy', str(int(node_id))],
                       capture_output=True, text=True, errors='replace',
                       timeout=timeout,
                       env=host_env() if env is None else env)
    except Exception:
        return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rc, out, _ = _run_cmd(['pw-cli', 'ls', 'Node'], timeout=1.0, env=env)
        if rc == 0 and not re.search(
                rf'^\s*id\s+{int(node_id)}\s*,', out, re.MULTILINE):
            return True
        time.sleep(0.05)
    return False


# ---------------------------------------------------------------------------
# PipeWire sink playback (mixed with system output)
# ---------------------------------------------------------------------------

def find_sink_for_card(card):
    """PipeWire sink node name for an ALSA card (dict, id or index)."""
    return _find_pw_node_for_card(card, 'Audio/Sink')


def sink_volume(sink_name):
    """(volume 0..1, muted) of a Pulse/PipeWire sink, or (1.0, False)."""
    try:
        items = _pactl_json_items('sinks', timeout=3.0)
        for item in items:
            if item.get('name') != sink_name:
                continue
            vol = 1.0
            chan = item.get('volume') or {}
            vals = []
            for ch in ('front-left', 'front-right', 'rear-left', 'rear-right'):
                entry = chan.get(ch)
                if isinstance(entry, dict) and 'value_percent' in entry:
                    text = str(entry['value_percent']).rstrip('%')
                    try:
                        vals.append(float(text) / 100.0)
                    except ValueError:
                        pass
            if vals:
                vol = max(vals)
            return vol, bool(item.get('mute'))
    except Exception:
        pass
    return 1.0, False


class PwOut:
    """4-channel 48 kHz S16_LE playback stream into a PipeWire sink.

    Mixing happens in PipeWire, so system audio that the user routes to the
    DualSense sink lands on channels 1-2 (speaker) while this stream drives
    channels 3-4 (haptics) of the same 4-channel device.
    """

    WRITE_TIMEOUT = 0.5

    def __init__(self, sink, rate=RATE, channels=CHANNELS,
                 latency_ms=AUDIO_LATENCY_MS, env=None, transport='auto'):
        sink = validate_sink_target(sink)
        if any(isinstance(value, bool)
               for value in (rate, channels, latency_ms)):
            raise AudioError(
                f'invalid PwOut audio parameters: rate={rate!r} '
                f'channels={channels!r} latency_ms={latency_ms!r}')
        try:
            rate = int(rate)
            channels = int(channels)
            latency_ms = int(latency_ms)
        except (TypeError, ValueError) as exc:
            raise AudioError(
                f'invalid PwOut audio parameters: rate={rate!r} '
                f'channels={channels!r} latency_ms={latency_ms!r}') from exc
        if not 1 <= rate <= 384000:
            raise AudioError(f'invalid audio rate: {rate}')
        if not 1 <= channels <= 8:
            raise AudioError(f'invalid audio channels: {channels}')
        if not 0 <= latency_ms <= 10000:
            raise AudioError(f'invalid audio latency_ms: {latency_ms}')
        if transport not in ('auto', 'pulse', 'pipewire'):
            raise AudioError(f'invalid audio transport: {transport!r}')
        transport = str(transport)
        env = sanitize_audio_env(env)
        self.sink = sink
        self.rate = rate
        self.channels = channels
        self.latency_ms = latency_ms
        self.transport = transport
        self.node_name = f'ds5-haptics-{os.getpid()}'
        self._env = env
        self._proc = None
        self._broken = False
        self._backend = None
        self._sample_format = 's16'
        self._stdin_fd = None
        self._target_sink_id = None
        self._lock = threading.RLock()

    @property
    def is_open(self):
        with self._lock:
            proc = self._proc
            return proc is not None and proc.poll() is None

    @property
    def pcm_name(self):
        return f'pw:{self.sink}'

    def _properties(self):
        return f'application.name={APP_NAME} node.name={self.node_name}'

    def _pwcat_cmd(self):
        cmd = [
            'pw-cat', '--playback', '--raw', '--format=s16',
            f'--rate={self.rate}', f'--channels={self.channels}',
        ]
        if self.channels == 4:
            cmd.append('--channel-map=FL,FR,RL,RR')
        cmd += [
            f'--latency={self.latency_ms}ms',
            '-P', self._properties(),
            f'--target={self.sink}', '-',
        ]
        return cmd

    def _pacat_cmd(self):
        cmd = [
            'pacat', '--playback', '--raw', '--format=float32le',
            f'--rate={self.rate}', f'--channels={self.channels}',
        ]
        if self.channels == 4:
            cmd.append(
                '--channel-map=front-left,front-right,rear-left,rear-right')
        cmd.append(f'--device={self.sink}')
        process_ms = (AUDIO_PROCESS_TIME_MS
                      if self.latency_ms == AUDIO_LATENCY_MS
                      else max(1, self.latency_ms // 2))
        cmd += [
            f'--latency-msec={self.latency_ms}',
            f'--process-time-msec={process_ms}',
            f'--client-name={APP_NAME}',
            f'--stream-name={self.node_name}',
        ]
        return cmd

    def open(self):
        with self._lock:
            if self._proc is not None:
                return self
        candidates = []
        allow_pw = self.transport in ('auto', 'pipewire')
        allow_pulse = self.transport in ('auto', 'pulse')
        if allow_pw and pw_cat_supports_raw():
            candidates.append(('pwcat', self._pwcat_cmd(), 's16'))
        if allow_pulse:
            candidates.append(('pacat', self._pacat_cmd(), 'float32le'))
        errors = []
        env = host_env() if self._env is None else self._env
        for backend, cmd, sample_format in candidates:
            try:
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, bufsize=0, env=env)
            except (FileNotFoundError, OSError) as exc:
                errors.append(f'{cmd[0]}: {exc}')
                continue
            time.sleep(0.05)
            rc = proc.poll()
            if rc is None or not isinstance(rc, int):
                stdin_fd = None
                try:
                    if proc.stdin is not None:
                        fd = proc.stdin.fileno()
                        if isinstance(fd, int) and fd >= 0:
                            os.set_blocking(fd, False)
                            stdin_fd = fd
                except (AttributeError, OSError, TypeError, ValueError):
                    stdin_fd = None
                with self._lock:
                    self._proc = proc
                    self._backend = backend
                    self._sample_format = sample_format
                    self._broken = False
                    self._stdin_fd = stdin_fd
                return self
            errors.append(f'{cmd[0]} exited rc={rc}')
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=0.2)
            except Exception:
                pass
        raise AudioError(
            f'PwOut: cannot start playback to {self.sink}: '
            f'{"; ".join(errors) if errors else "no playback backend"}')

    def _stream_input(self):
        try:
            data = _pactl_json_items(
                'sink-inputs', timeout=3.0, env=self._env)
        except AudioError:
            return None
        if not isinstance(data, list):
            return None
        exact = []
        legacy = []
        for item in data:
            if not isinstance(item, dict):
                continue
            props = item.get('properties') or {}
            if not isinstance(props, dict):
                continue
            # pw-cat publishes node.name=self.node_name; pacat uses
            # media.name for --stream-name while node.name is the client name.
            if (props.get('node.name') == self.node_name
                    or props.get('media.name') == self.node_name):
                exact.append(item)
            elif props.get('application.name') == APP_NAME:
                legacy.append(item)
        if exact:
            return exact[0]
        if len(legacy) == 1:
            return legacy[0]
        return None

    def ensure_target(self):
        """Re-pin the stream after PipeWire moves it on a default-sink change."""
        if not self.is_open:
            return False
        item = self._stream_input()
        if item is None or item.get('index') is None:
            return False
        current_sink = item.get('sink')
        if (self._target_sink_id is not None
                and current_sink == self._target_sink_id):
            return False
        if self._env is None:
            rc, out, _ = _run_cmd(
                ['pactl', 'list', 'short', 'sinks'], timeout=2.0)
        else:
            rc, out, _ = _run_cmd(
                ['pactl', 'list', 'short', 'sinks'], timeout=2.0,
                env=self._env)
        if rc != 0:
            return False
        want = None
        for line in out.splitlines():
            parts = line.split('\t')
            if len(parts) >= 2 and parts[1] == self.sink:
                try:
                    want = int(parts[0])
                except ValueError:
                    pass
                break
        if want is None:
            self._target_sink_id = None
            return False
        self._target_sink_id = want
        if current_sink == want:
            return False
        if self._env is None:
            rc, _, _ = _run_cmd(
                ['pactl', 'move-sink-input', str(item['index']), str(want)],
                timeout=2.0)
        else:
            rc, _, _ = _run_cmd(
                ['pactl', 'move-sink-input', str(item['index']), str(want)],
                timeout=2.0, env=self._env)
        return rc == 0

    def _write_stdin(self, data):
        proc = self._proc
        stdin = proc.stdin if proc is not None else None
        if stdin is None:
            self._broken = True
            raise AudioError('PwOut is not open')
        backend = self._backend or 'pw-cat'
        view = memoryview(data)
        total = len(view)
        offset = 0
        timeout = max(0.001, float(getattr(self, 'WRITE_TIMEOUT', 0.5)))
        deadline = time.monotonic() + timeout
        while offset < total:
            try:
                written = stdin.write(view[offset:])
            except BlockingIOError:
                written = 0
            except (BrokenPipeError, OSError) as exc:
                self._broken = True
                raise AudioError(
                    f'{backend} playback stream closed: {exc}') from exc
            if written is None:
                # RawIOBase/BufferedWriter in non-blocking mode signals EAGAIN
                # by returning None.
                written = 0
            elif not isinstance(written, int):
                # Non-standard file-like object (tests/mocks): assume complete.
                written = total - offset
            if written < 0:
                written = 0
            if written > 0:
                offset += min(written, total - offset)
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._broken = True
                raise AudioError(
                    f'{backend} playback stream write timed out after '
                    f'{timeout:.2f}s')
            fd = self._stdin_fd
            if fd is not None and fd >= 0:
                try:
                    select.select([], [fd], [], min(remaining, 0.05))
                except (OSError, ValueError):
                    pass
            else:
                time.sleep(min(0.001, remaining))
        try:
            stdin.flush()
        except BlockingIOError:
            pass
        except (BrokenPipeError, OSError) as exc:
            self._broken = True
            raise AudioError(
                f'{backend} playback stream closed: {exc}') from exc

    def write_floats(self, frames):
        with self._lock:
            if self._proc is None or self._broken:
                raise AudioError('PwOut is not open')
            arr = np.asarray(frames, dtype=np.float32)
            if arr.ndim != 2 or arr.shape[1] != self.channels:
                raise ValueError(
                    f'expected float array shape (n, {self.channels}), got {arr.shape}')
            if self._sample_format == 'float32le':
                arr = np.nan_to_num(arr, nan=0.0, posinf=1.0, neginf=-1.0)
                arr = np.clip(arr, -1.0, 1.0)
                data = np.ascontiguousarray(arr, dtype='<f4').tobytes()
            else:
                data = float32_to_s16(arr, channels=self.channels).tobytes()
            self._write_stdin(data)

    def close(self):
        with self._lock:
            proc = self._proc
            self._proc = None
            self._stdin_fd = None
            self._target_sink_id = None
            if proc is None:
                return
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
