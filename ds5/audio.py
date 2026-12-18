"""ALSA and PipeWire audio helpers for DualSense on Linux.

This module intentionally depends only on numpy + the Python standard library
(plus the system libasound.so.2 loaded with ctypes for direct ALSA playback).
"""
from __future__ import annotations

import ctypes
import glob
import json
import os
import re
import select
import subprocess
import time
from collections import namedtuple

import numpy as np

DS_VENDOR = 0x054C
DS_PRODUCTS = (0x0CE6, 0x0DF2)

PROC_ASOUND_CARDS = '/proc/asound/cards'
SYS_SOUND = '/sys/class/sound'

RATE = 48000
CHANNELS = 4

# ALSA enum values (stable ABI).
SND_PCM_STREAM_PLAYBACK = 0
SND_PCM_ACCESS_RW_INTERLEAVED = 3
SND_PCM_FORMAT_S16_LE = 2

_EPIPE = -32
_ESTRPIPE = -86


class AudioError(RuntimeError):
    """Audio subsystem error with a user-facing message."""


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------

def _read_text(path):
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            return f.read().strip()
    except OSError:
        return ''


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
            if ' at usb-' in cont.lower() or 'usb' in current['driver'].lower():
                current['bus'] = 'usb'
            elif 'bluetooth' in cont.lower() or 'bt' in cont.lower():
                current['bus'] = 'bt'
    for c in cards.values():
        if c['bus'] is None:
            txt = ' '.join((c.get('driver', ''), c.get('name', ''),
                            c.get('longname', ''))).lower()
            if 'usb' in txt or 'vhci' in txt:
                c['bus'] = 'usb'
            elif 'bluetooth' in txt or 'btusb' in txt:
                c['bus'] = 'bt'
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

    @property
    def is_open(self):
        return self._pcm is not None

    @property
    def pcm_name(self):
        card = self.card if self.card is not None else '?'
        return f'hw:{card},{self.device}'

    @staticmethod
    def floats_to_s16(frames, channels=CHANNELS):
        return float32_to_s16(frames, channels=channels)

    def open(self):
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
            lib.snd_pcm_close(pcm)
            raise AudioError(
                f'cannot configure ALSA device {name.decode()} '
                f'({self.channels}ch {self.rate}Hz S16_LE): {msg} (code {rc})')
        self._lib = lib
        self._pcm = pcm
        return self

    def _write_all(self, arr):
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
        pcm = self._pcm
        lib = self._lib
        self._pcm = None
        self._lib = None
        if pcm is None:
            return
        try:
            if lib is not None:
                # Let the small ring buffer finish (e.g. short haptic burst)
                # then close. Tolerate errors if the device disappeared.
                lib.snd_pcm_drain(pcm)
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

_STRIPPED_ENV_KEYS = (
    'LD_LIBRARY_PATH',
    'LD_PRELOAD',
    'LD_AUDIT',
    'GCONV_PATH',
    'LOCPATH',
    'PYTHONPATH',
    'PYTHONHOME',
    'GI_TYPELIB_PATH',
    'GSETTINGS_SCHEMA_DIR',
    'GDK_PIXBUF_MODULE_FILE',
    'PYTHONSAFEPATH',
    'DS5_LIB_DIR',
)

_PW_CAT_RAW_SUPPORT = None


def host_env():
    """Return a copy of the host environment safe for external commands.

    AppImage/AppDir launchers inject library and Python search paths that
    break system tools (PipeWire, pactl, parec, pw-cat).  Remove those while
    keeping session/socket variables such as XDG_RUNTIME_DIR,
    DBUS_SESSION_BUS_ADDRESS, PULSE_SERVER and DISPLAY intact.
    """
    env = os.environ.copy()
    for key in _STRIPPED_ENV_KEYS:
        env.pop(key, None)
    # Tool output parsing (pactl JSON/text, pw-*) expects C numeric separators.
    env['LC_ALL'] = 'C'
    return env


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
            timeout=2.0, env=host_env())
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
                           timeout=timeout, **kwargs)
        return p.returncode, p.stdout, p.stderr
    except FileNotFoundError:
        return 127, '', f'{cmd[0]}: not found'
    except subprocess.TimeoutExpired:
        return 124, '', f'{cmd[0]}: timed out'
    except OSError as exc:
        return 1, '', str(exc)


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


def _looks_like_dualsense(text):
    t = (text or '').lower()
    if 'dualsense' in t:
        return True
    # Also catch generic Controller cards that carry the Sony USB id.
    if '054c' in t and ('0ce6' in t or '0df2' in t):
        return True
    return False


def is_virtual_mic_sink(name):
    """Return True for the runtime virtual microphone sink name."""
    return str(name or '').startswith('ds5-mic-dn')


def select_restore_default_sink(previous, virtual_name, available=()):
    """Pick a non-virtual sink to restore as default.

    Prefer *previous* when it is valid; otherwise return the first available
    sink that is neither the virtual sink nor another virtual mic sink.
    """
    prev = str(previous or '').strip()
    virtual_name = str(virtual_name or '').strip()
    if prev and prev != virtual_name and not is_virtual_mic_sink(prev):
        return prev
    for name in available or ():
        name = str(name or '').strip()
        if (not name or name == virtual_name
                or is_virtual_mic_sink(name)):
            continue
        return name
    return ''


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
    for kind, cmd in (
            ('cards', ['pactl', '-f', 'json', 'list', 'cards']),
            ('sinks', ['pactl', '-f', 'json', 'list', 'sinks']),
            ('sources', ['pactl', '-f', 'json', 'list', 'sources'])):
        rc, out, _ = _run_cmd(cmd, timeout=3.0)
        if rc != 0:
            raise AudioError(f'pactl failed for {kind}: rc={rc}')
        try:
            data = json.loads(out)
        except Exception as exc:
            raise AudioError(f'cannot parse pactl JSON for {kind}: {exc}') from exc
        for item in data:
            if not _looks_like_dualsense(_endpoint_text(item)):
                continue
            props = item.get('properties') or {}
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


def _find_pw_node_for_card(card, media_class):
    names, indexes = _card_identifiers(card)
    if not names and not indexes:
        return None
    rc, out, _ = _run_cmd(['pw-dump'], timeout=5.0)
    if rc != 0:
        return None
    try:
        data = json.loads(out)
    except Exception:
        return None
    for obj in data:
        if obj.get('type') != 'PipeWire:Interface:Node':
            continue
        props = (obj.get('info') or {}).get('props') or {}
        if props.get('media.class') != media_class:
            continue
        if _pw_node_props_match_card(props, names, indexes):
            node_name = str(props.get('node.name', ''))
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

DEFAULT_4CH_CHANNEL_MAP = 'front-left,front-right,rear-left,rear-right'

MonitorPlan = namedtuple(
    'MonitorPlan', 'target channels channel_map is_dualsense')


def resolve_monitor_plan(sink=None, default_sink=None, sink_channels=None):
    """Shared monitor target/channel resolution for backend and engine.

    Non-DualSense default sinks are always captured as 2 channels, regardless
    of their native channel count.  A DualSense target is captured as 4
    channels with an explicit channel map; if the sink reports fewer than 4
    channels we refuse to downmix into FL/FR.
    """
    default = str(default_sink or '').strip()
    if not default:
        raise AudioError('无法确定默认输出 sink（系统音频监听不可用）')
    sink = str(sink or '').strip()
    if sink and default == sink:
        target = sink
        is_dualsense = True
    else:
        target = default
        try:
            is_dualsense = bool(_looks_like_dualsense(target))
        except Exception:
            is_dualsense = False
    if not is_dualsense:
        return MonitorPlan(target, 2, None, False)
    try:
        detected = int(sink_channels(target)) if callable(sink_channels) else 0
    except Exception:
        detected = 0
    if detected < 4:
        raise AudioError(
            f'无法以 4 声道采集系统监听 {target}'
            f'（检测到 {detected} 声道，拒绝 2 声道下混）')
    return MonitorPlan(target, 4, DEFAULT_4CH_CHANNEL_MAP, True)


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
                 backend='auto', fallback=True, channel_map=None):
        if source and sink:
            raise ValueError('pass either sink or source, not both')
        self.sink = sink
        self.rate = int(rate)
        self.channels = int(channels)
        self.backend = backend
        self.fallback = bool(fallback)
        if channel_map is None:
            channel_map = self.DEFAULT_CHANNEL_MAPS.get(self.channels)
        self.channel_map = channel_map
        if source:
            self.source = source
        elif sink:
            self.source = sink if sink.endswith('.monitor') else sink + '.monitor'
        else:
            self.source = None
        self._proc = None
        self._out_fd = None
        self._buf = bytearray()
        self._active_backend = None
        self._last_error = None

    @property
    def active(self):
        return self._proc is not None and self._proc.poll() is None

    def _spawn_parec(self, source, env=None):
        cmd = [
            'parec', '--raw', '--format=float32le',
            f'--rate={self.rate}', f'--channels={self.channels}',
        ]
        if self.channel_map:
            cmd.append(f'--channel-map={self.channel_map}')
        cmd += [
            f'--device={source}',
            '--latency-msec=20', '--process-time-msec=10',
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
        cmd += [f'--target={source}', '-']
        return subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0,
            env=host_env() if env is None else env)

    def _setup_proc(self, proc, backend):
        self._proc = proc
        self._out_fd = proc.stdout.fileno()
        os.set_blocking(self._out_fd, False)
        self._active_backend = backend
        self._buf.clear()

    def start(self):
        if self._proc is not None:
            return self
        source = self.source or resolve_monitor_source(sink=self.sink)
        self.source = source
        errors = []
        use_parec = self.backend in ('auto', 'parec')
        use_pwcat = self.backend in ('auto', 'pwcat', 'pw-cat')
        if use_parec:
            try:
                proc = self._spawn_parec(source)
            except (FileNotFoundError, OSError) as exc:
                errors.append(f'parec: {exc}')
                proc = None
            if proc is not None:
                # Give parec a brief moment to fail fast on a bad device.
                time.sleep(0.05)
                rc = proc.poll()
                if rc is None:
                    self._setup_proc(proc, 'parec')
                    return self
                errors.append(f'parec exited with rc={rc}')
                try:
                    proc.stdout.close()
                except Exception:
                    pass
                if self.backend == 'parec':
                    raise AudioError(
                        f'MonitorTap: parec failed for {source}: '
                        f'{"; ".join(errors)}')
        if use_pwcat:
            if not pw_cat_supports_raw():
                errors.append(
                    'pw-cat: --raw/--properties not supported '
                    '(PipeWire too old; need parec from pulseaudio-utils)')
                use_pwcat = False
        if use_pwcat:
            try:
                proc = self._spawn_pwcat(source)
            except (FileNotFoundError, OSError) as exc:
                errors.append(f'pw-cat: {exc}')
                proc = None
            if proc is not None:
                time.sleep(0.05)
                rc = proc.poll()
                if rc is None:
                    self._setup_proc(proc, 'pwcat')
                    return self
                errors.append(f'pw-cat exited with rc={rc}')
                try:
                    proc.stdout.close()
                except Exception:
                    pass
        self._last_error = '; '.join(errors) if errors else 'no capture backend'
        raise AudioError(
            f'MonitorTap: cannot capture monitor source {source}: {self._last_error}')

    def _maybe_fallback(self):
        if (self._active_backend == 'parec' and self.fallback
                and self.backend == 'auto' and self.source):
            proc = self._proc
            if proc is not None and proc.poll() is not None and not self._buf:
                if not pw_cat_supports_raw():
                    return False
                try:
                    new_proc = self._spawn_pwcat(self.source)
                    time.sleep(0.02)
                    if new_proc.poll() is None:
                        self._close_proc()
                        self._setup_proc(new_proc, 'pwcat')
                        return True
                    new_proc.kill()
                except Exception:
                    pass
        return False

    def read(self, n_frames, timeout=0.1):
        """Read n_frames of float32 stereo (n, 2); zero-pads on timeout."""
        n_frames = int(n_frames)
        if n_frames <= 0:
            return np.zeros((0, self.channels), dtype=np.float32)
        if self._proc is None:
            raise AudioError('MonitorTap is not started; call start() first')
        frame_bytes = self.channels * 4
        need = n_frames * frame_bytes
        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        got_eof = False
        while len(self._buf) < need:
            fd = self._out_fd
            if fd is None:
                break
            if deadline is None:
                wait = 0.1
            else:
                wait = deadline - time.monotonic()
                if wait < 0:
                    wait = 0.0
            try:
                ready, _, _ = select.select([fd], [], [], wait)
            except (OSError, ValueError):
                break
            if not ready:
                if self._proc.poll() is not None:
                    if not self._maybe_fallback():
                        break
                    continue
                if deadline is not None and time.monotonic() >= deadline:
                    break
                continue
            try:
                chunk = os.read(fd, 4096)
            except BlockingIOError:
                continue
            except OSError:
                break
            if not chunk:
                got_eof = True
                if self._maybe_fallback():
                    continue
                break
            self._buf.extend(chunk)
            # Bound backlog so a stalled consumer cannot accumulate stale
            # system-audio blocks; drop whole oldest frames.
            max_backlog = max(need * 4, frame_bytes)
            if len(self._buf) > max_backlog:
                excess = len(self._buf) - max_backlog
                drop = ((excess + frame_bytes - 1) // frame_bytes) * frame_bytes
                del self._buf[:drop]
            if deadline is not None and time.monotonic() >= deadline and len(self._buf) >= need:
                break
        if got_eof and self._maybe_fallback():
            # Try to satisfy the request from the fallback backend.
            return self.read(n_frames, timeout=max(0.05, (deadline or time.monotonic()) - time.monotonic()))

        avail = min(n_frames, len(self._buf) // frame_bytes)
        take = avail * frame_bytes
        raw = bytes(self._buf[:take])
        del self._buf[:take]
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
        proc = self._proc
        self._proc = None
        self._out_fd = None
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
                try:
                    proc.wait(timeout=0.5)
                except Exception:
                    proc.kill()
                    try:
                        proc.wait(timeout=0.5)
                    except Exception:
                        pass
        except Exception:
            pass

    def close(self):
        self._close_proc()
        self._buf.clear()
        self._active_backend = None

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


def _pulse_module_id_for_sink(sink_name, env=None):
    try:
        items = _pactl_json_items('sinks', env=env)
    except AudioError:
        return None
    for item in items:
        if str(item.get('name', '')) != sink_name:
            continue
        candidates = [item.get('owner_module')]
        props = item.get('properties') or {}
        candidates.append(props.get('pulse.module.id'))
        for value in candidates:
            if value is None:
                continue
            try:
                module_id = int(str(value).strip())
            except (TypeError, ValueError):
                continue
            if 0 < module_id < 0xFFFFFFFF:
                return module_id
    return None


def _pulse_module_is_null_sink(module_id, sink_name, env=None):
    if module_id is None:
        return False
    rc, out, _ = _run_cmd(['pactl', 'list', 'short', 'modules'],
                          timeout=2.0, env=env)
    if rc != 0:
        return False
    for line in out.splitlines():
        parts = line.split('\t')
        if len(parts) < 2:
            continue
        try:
            index = int(parts[0].strip())
        except ValueError:
            continue
        if index != int(module_id):
            continue
        name = parts[1].strip()
        args = parts[2].strip() if len(parts) >= 3 else ''
        return name == 'module-null-sink' and f'sink_name={sink_name}' in args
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
        self.name = name
        self.node_id = node_id
        self._closed = False

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            destroy_pw_node(self.node_id)
        except Exception:
            pass


def create_pulse_null_sink(name, description=None, channels=2, timeout=3.0,
                           env=None):
    """Create a Pulse null sink via module-null-sink.

    Works with both PulseAudio and pipewire-pulse (no pw-cli/pw-dump needed).
    Returns a handle whose close() unloads the module.
    """
    if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*', name):
        raise AudioError(f'invalid virtual sink name: {name!r}')
    try:
        channels = int(channels)
    except (TypeError, ValueError) as exc:
        raise AudioError(f'invalid virtual sink channels: {channels!r}') from exc
    if channels < 1 or channels > 8:
        raise AudioError(f'invalid virtual sink channels: {channels}')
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
        safe_desc = re.sub(r'[^A-Za-z0-9_.-]+', '_',
                           str(description).strip()).strip('_')
        if safe_desc:
            args += f' sink_properties=device.description={safe_desc}'
    rc, out, err = _run_cmd(
        ['pactl', 'load-module', 'module-null-sink', args],
        timeout=timeout + 2.0, env=env)
    if rc != 0:
        raise AudioError(
            f'pactl load-module module-null-sink failed (rc={rc}): '
            f'{(err or out).strip()}')
    match = re.search(r'\b(\d+)\b', out or '')
    if not match:
        raise AudioError(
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
        raise AudioError(
            f'virtual sink {name} did not appear in PulseAudio/PipeWire')
    return PulseVirtualSink(name, module_id, env=env)


def create_null_sink(name, description=None, channels=2, timeout=3.0,
                     env=None, confirm_sink=True):
    """Create a runtime PipeWire null Audio/Sink and return its node id.

    Uses pw-cli create-node adapter with a null-audio-sink factory and
    object.linger=true so the node survives the pw-cli client disconnecting.
    """
    # Remove a stale node with the exact same name first.
    if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*', name):
        raise AudioError(f'invalid virtual sink name: {name!r}')
    existing = pw_node_id_by_name(name, timeout=timeout, env=env)
    if existing is not None:
        destroy_pw_node(existing, timeout=timeout, env=env)

    desc_part = ''
    if description:
        safe_desc = re.sub(r'[^A-Za-z0-9_.-]+', '_',
                           str(description).strip()).strip('_')
        if safe_desc:
            desc_part = f' node.description="{safe_desc}"'
    position = 'FL FR' if int(channels) == 2 else ' '.join(
        ['FL', 'FR'] + [f'AUX{i}' for i in range(int(channels) - 2)])
    props = (
        '{ factory.name=support.null-audio-sink '
        f'node.name={name} '
        'media.class=Audio/Sink '
        f'audio.position=[{position}]'
        f'{desc_part} '
        'object.linger=true }'
    )
    try:
        p = subprocess.run(['pw-cli', 'create-node', 'adapter', props],
                           text=True, capture_output=True,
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
                       capture_output=True, text=True, timeout=timeout,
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

    def __init__(self, sink, rate=RATE, channels=CHANNELS, latency_ms=20,
                 env=None, transport='auto'):
        self.sink = sink
        self.rate = int(rate)
        self.channels = int(channels)
        self.latency_ms = int(latency_ms)
        self.transport = transport
        self.node_name = f'ds5-haptics-{os.getpid()}'
        self._env = env
        self._proc = None
        self._broken = False
        self._backend = None
        self._sample_format = 's16'

    @property
    def is_open(self):
        return self._proc is not None and self._proc.poll() is None

    @property
    def pcm_name(self):
        return f'pw:{self.sink}'

    def _properties(self):
        return f'application.name=dualsense-linux node.name={self.node_name}'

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
        cmd += [
            f'--latency-msec={self.latency_ms}',
            f'--process-time-msec={max(1, self.latency_ms // 2)}',
            '--client-name=dualsense-linux',
            f'--stream-name={self.node_name}',
        ]
        return cmd

    def open(self):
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
                self._proc = proc
                self._backend = backend
                self._sample_format = sample_format
                self._broken = False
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
        raise AudioError(
            f'PwOut: cannot start playback to {self.sink}: '
            f'{"; ".join(errors) if errors else "no playback backend"}')

    def _stream_input(self):
        rc, out, _ = _run_cmd(['pactl', '-f', 'json', 'list', 'sink-inputs'], timeout=3.0)
        if rc != 0:
            return None
        try:
            data = json.loads(out)
        except Exception:
            return None
        for item in data:
            props = item.get('properties') or {}
            if (props.get('node.name') == self.node_name
                    or props.get('application.name') == 'dualsense-linux'):
                return item
        return None

    def ensure_target(self):
        """Re-pin the stream after PipeWire moves it on a default-sink change."""
        if not self.is_open:
            return False
        item = self._stream_input()
        if item is None or item.get('index') is None:
            return False
        rc, out, _ = _run_cmd(['pactl', 'list', 'short', 'sinks'], timeout=2.0)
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
        if want is None or item.get('sink') == want:
            return False
        rc, _, _ = _run_cmd(['pactl', 'move-sink-input', str(item['index']), str(want)], timeout=2.0)
        return rc == 0

    def write_floats(self, frames):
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
        try:
            self._proc.stdin.write(data)
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            self._broken = True
            backend = self._backend or 'pw-cat'
            raise AudioError(f'{backend} playback stream closed: {exc}') from exc

    def close(self):
        proc = self._proc
        self._proc = None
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
