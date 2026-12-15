#!/usr/bin/env python3
"""CLI probe for DualSense audio on Linux/PipeWire.

Default invocation is silent/dry-run: it only lists discovered cards and
PipeWire endpoints. Sound is only emitted when --play is given.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

import numpy as np

# Allow running directly from the repository root or elsewhere.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5.audio import (  # noqa: E402
    AlsaOut,
    AudioError,
    MonitorTap,
    find_dualsense_card,
    list_dualsense_cards,
    list_dualsense_endpoints,
)
from ds5.mic import MicBridge  # noqa: E402


def make_test_burst(duration=0.03, amplitude=0.02, rate=48000, channels=4):
    """Short quiet haptic burst: sine on channels 2/3, silence elsewhere."""
    n = max(1, int(round(float(duration) * rate)))
    t = np.arange(n, dtype=np.float64) / rate
    wave = np.sin(2.0 * np.pi * 120.0 * t) * float(amplitude)
    # Tiny fade in/out (2 ms or less) to avoid clicks.
    fade = min(0.002, duration / 4.0) if duration > 0 else 0.0
    if fade > 0:
        env = np.minimum(1.0, np.minimum(t, (n / rate - t)) / fade)
        env = np.clip(env, 0.0, 1.0)
        wave *= env
    frames = np.zeros((n, channels), dtype=np.float32)
    if channels >= 4:
        frames[:, 2] = wave.astype(np.float32)
        frames[:, 3] = wave.astype(np.float32)
    elif channels == 2:
        frames[:, 0] = wave.astype(np.float32)
        frames[:, 1] = wave.astype(np.float32)
    return frames


def cmd_list(args):
    try:
        cards = list_dualsense_cards()
    except Exception as exc:
        cards = []
        print(f'card discovery error: {exc}', file=sys.stderr)
    try:
        endpoints = list_dualsense_endpoints()
    except Exception as exc:
        endpoints = {'cards': [], 'sinks': [], 'sources': []}
        print(f'endpoint discovery error: {exc}', file=sys.stderr)

    if args.json:
        print(json.dumps({'cards': cards, 'endpoints': endpoints}, indent=2))
        return 0
    print('DualSense ALSA cards:')
    if cards:
        for c in cards:
            print(f"  card {c['index']}: {c['name']} [{c['id']}] "
                  f"bus={c['bus']} usb={c['vendor']:04x}:{c['product']:04x}"
                  f"{' (Edge)' if c.get('is_edge') else ''}")
    else:
        print('  (none)')
    for kind in ('cards', 'sinks', 'sources'):
        print(f'DualSense PipeWire {kind}:')
        items = endpoints.get(kind, [])
        if not items:
            print('  (none)')
            continue
        for item in items:
            extra = ''
            if kind == 'sinks':
                extra = f" monitor={item.get('monitor')}"
            elif kind == 'sources':
                extra = f" monitor={bool(item.get('is_monitor'))}"
            print(f"  {item.get('name')}  ({item.get('description', '')}){extra}")
    return 0


def cmd_burst(args):
    frames = make_test_burst(args.duration, args.amplitude)
    try:
        card = args.card if args.card is not None else find_dualsense_card(prefer_bus='usb')
    except AudioError as exc:
        card = None
        err = str(exc)
    else:
        err = None
    label = f'hw:{card},0' if card is not None else 'hw:<card>,0 (not found)'
    print(f'burst: device={label} frames={frames.shape[0]} '
          f'duration={args.duration*1000:.1f}ms amplitude={args.amplitude} '
          f'channels=haptics(2,3) peak={float(np.max(np.abs(frames))):.4f}')
    if not args.play:
        print('dry-run: no audio output (pass --play to emit the quiet burst)')
        if err:
            print(f'note: {err}', file=sys.stderr)
        return 0
    if card is None:
        print(f'error: {err}', file=sys.stderr)
        return 1
    try:
        with AlsaOut(card=card) as out:
            out.write_floats(frames)
        print('burst sent to ALSA device')
        return 0
    except AudioError as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 1


def cmd_monitor(args):
    duration = float(args.monitor)
    tap = MonitorTap(sink=args.sink, source=args.source)
    frames_read = 0
    sumsq = np.zeros(2, dtype=np.float64)
    try:
        tap.start()
        print(f'monitor: source={tap.source} duration={duration}s')
        start = time.monotonic()
        deadline = start + duration
        chunk_frames = 480
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            timeout = min(0.5, max(0.01, remaining))
            data = tap.read(chunk_frames, timeout)
            if data.size:
                sumsq += np.sum(data.astype(np.float64) ** 2, axis=0)
                frames_read += data.shape[0]
        elapsed = time.monotonic() - start
    except AudioError as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 1
    finally:
        tap.close()
    rms = np.sqrt(sumsq / max(frames_read, 1))
    if args.json:
        print(json.dumps({
            'source': tap.source, 'seconds': elapsed,
            'frames': frames_read, 'rms': float(np.sqrt(np.mean(rms ** 2))),
            'rms_channels': [float(x) for x in rms],
        }))
    else:
        print(f'monitor: elapsed={elapsed:.2f}s frames={frames_read} '
              f'rms={float(np.sqrt(np.mean(rms ** 2))):.6f} '
              f'rms_l={rms[0]:.6f} rms_r={rms[1]:.6f}')
    return 0


def cmd_mic(args):
    duration = float(args.mic)
    bridge = MicBridge(source=args.source, strength=args.strength)
    try:
        bridge.start()
        stdout = sys.stdout
        print(f'mic: source={bridge.source} sink={bridge.sink_name} '
              f'duration={duration}s', file=stdout)
        start = time.monotonic()
        deadline = start + duration
        while time.monotonic() < deadline:
            time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
        elapsed = time.monotonic() - start
        st = bridge.status()
    except AudioError as exc:
        print(f'error: {exc}', file=sys.stderr)
        bridge.stop()
        return 1
    finally:
        bridge.stop()
    before = st.get('input_rms', 0.0)
    after = st.get('output_rms', 0.0)
    if args.json:
        print(json.dumps({
            'source': st.get('source'), 'sink': st.get('sink'),
            'seconds': elapsed, 'rms_before': before, 'rms_after': after,
            'level': st.get('level', 0.0),
        }))
    else:
        print(f'mic: elapsed={elapsed:.2f}s rms_before={before:.6f} '
              f'rms_after={after:.6f} level={st.get("level", 0.0):.6f}')
    return 0


def _normalize_argv(argv):
    """Support simple positional commands in addition to flags."""
    if not argv:
        return argv
    first = argv[0]
    if first in ('list', 'burst', 'monitor', 'mic'):
        rest = list(argv[1:])
        if first == 'list':
            return ['--list'] + rest
        if first == 'burst':
            return ['--burst'] + rest
        if first in ('monitor', 'mic'):
            if rest and not rest[0].startswith('-'):
                try:
                    sec = float(rest[0])
                    return [f'--{first}={sec}'] + rest[1:]
                except ValueError:
                    pass
            return [f'--{first}'] + rest
    return argv


def build_parser():
    p = argparse.ArgumentParser(
        description='DualSense audio probe (default: list + dry-run, silent)')
    p.add_argument('--list', action='store_true',
                   help='list DualSense ALSA cards and PipeWire endpoints')
    p.add_argument('--burst', action='store_true',
                   help='prepare the short 4ch hw test burst (dry-run unless --play)')
    p.add_argument('--play', action='store_true',
                   help='actually emit the quiet test burst (implies --burst)')
    p.add_argument('--duration', type=float, default=0.03,
                   help='burst duration in seconds (default 0.03)')
    p.add_argument('--amplitude', type=float, default=0.02,
                   help='burst amplitude on haptic channels (default 0.02)')
    p.add_argument('--card', type=int, default=None,
                   help='override ALSA card index for burst')
    p.add_argument('--monitor', nargs='?', const=2.0, type=float,
                   default=None, metavar='SECONDS',
                   help='capture system monitor for N seconds and print RMS')
    p.add_argument('--mic', nargs='?', const=2.0, type=float, default=None,
                   metavar='SECONDS',
                   help='run MicBridge for N seconds and print RMS before/after')
    p.add_argument('--source', default=None,
                   help='explicit PipeWire source name for monitor/mic')
    p.add_argument('--sink', default=None,
                   help='explicit sink name (or monitor source) for monitor')
    p.add_argument('--strength', type=float, default=0.5,
                   help='MicBridge denoise strength 0..1 (default 0.5)')
    p.add_argument('--json', action='store_true', help='JSON output where supported')
    return p


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    argv = _normalize_argv(argv)
    parser = build_parser()
    args = parser.parse_args(argv)

    did = False
    rc = 0
    if args.list:
        rc = cmd_list(args)
        did = True
    if args.play or args.burst:
        rc = cmd_burst(args) or rc
        did = True
    if args.monitor is not None:
        rc = cmd_monitor(args) or rc
        did = True
    if args.mic is not None:
        rc = cmd_mic(args) or rc
        did = True
    if not did:
        # Default: list endpoints and state that nothing was played.
        rc = cmd_list(args)
        print('dry-run: no sound played (use --play for the quiet burst, '
              '--monitor N, or --mic N)')
    return rc


if __name__ == '__main__':
    sys.exit(main())
