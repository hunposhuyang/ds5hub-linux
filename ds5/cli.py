"""Command line interface for debugging the DualSense stack."""
import argparse
import sys
import time

from .config import Config
from .device import enumerate_devices
from . import triggers


def cmd_devices(_args):
    for d in enumerate_devices():
        print(f'{d.bus:4} {d.vendor:04x}:{d.product:04x} {d.path} {d.uniq} {d.name}')
    return 0


def cmd_status(_args):
    from .engine import Engine
    cfg = Config()
    eng = Engine(cfg, manage_bridge=False)
    eng.start()
    try:
        for _ in range(16):
            time.sleep(0.1)
            if eng.link is not None:
                break
        print('device:', eng.status.get('device'), 'bus:', eng.status.get('bus'))
        print('battery:', eng.status.get('battery'))
        print('audio:', eng.status.get('audio'), 'haptics:', eng.status.get('haptics'), 'mic:', eng.status.get('mic'))
        if eng.status.get('error'):
            print('error:', eng.status['error'])
    finally:
        eng.stop()
    return 0


def cmd_triggers(args):
    from .engine import Engine
    cfg = Config()
    if args.preset:
        cfg.set(f'trig_preset_{args.side}', args.preset)
    for name in ('start', 'strength', 'end', 'freq'):
        value = getattr(args, name)
        if value is not None:
            cfg.set(triggers.key(name, args.side), value)
    cfg.set('triggers_enabled', True)
    eng = Engine(cfg)
    eng.start()
    try:
        for _ in range(30):
            time.sleep(0.1)
            if eng.link is not None and eng._engine is not None:
                break
        time.sleep(0.2)
        eng._apply_triggers(force=True)
        print('applied:', cfg.get(f'trig_preset_{args.side}'))
        if args.hold:
            time.sleep(args.hold)
    finally:
        if not args.keep:
            eng._apply_triggers(force_off=True)
            time.sleep(0.1)
        eng.stop()
    return 0


def cmd_haptics_test(args):
    from .engine import Engine
    cfg = Config()
    eng = Engine(cfg)
    eng.start()
    try:
        for _ in range(40):
            time.sleep(0.1)
            if eng._out is not None:
                break
        if eng._out is None:
            print('audio output unavailable:', eng.status.get('error'))
            return 1
        for _ in range(args.repeat):
            eng.test_haptics(args.kind)
            time.sleep(0.15)
        return 0
    finally:
        eng.stop()


def cmd_speaker(args):
    from .engine import Engine
    cfg = Config()
    cfg.set('speaker_enabled', args.on == 'on')
    if args.volume is not None:
        cfg.set('speaker_volume', args.volume)
    if args.preamp is not None:
        cfg.set('speaker_preamp', args.preamp)
    if args.output:
        cfg.set('speaker_output', args.output)
    eng = Engine(cfg)
    eng.start()
    try:
        for _ in range(20):
            time.sleep(0.1)
            if eng.link is not None:
                break
        eng._apply_speaker()
        print('speaker:', cfg.get('speaker_enabled'), 'vol', cfg.get('speaker_volume'), 'preamp', cfg.get('speaker_preamp'), cfg.get('speaker_output'))
    finally:
        eng.stop()
    return 0


def cmd_bridge(_args):
    from .bridge import run_bridge
    return run_bridge()


def main(argv=None):
    p = argparse.ArgumentParser(prog='ds5ctl')
    sub = p.add_subparsers(dest='cmd', required=True)

    sub.add_parser('devices').set_defaults(fn=cmd_devices)

    q = sub.add_parser('status')
    q.set_defaults(fn=cmd_status)

    q = sub.add_parser('triggers')
    q.add_argument('side', choices=('L', 'R'))
    q.add_argument('preset', choices=list(triggers.PRESETS), nargs='?')
    q.add_argument('--start', type=int)
    q.add_argument('--strength', type=int)
    q.add_argument('--end', type=int)
    q.add_argument('--freq', type=int)
    q.add_argument('--hold', type=float, default=0.0)
    q.add_argument('--keep', action='store_true')
    q.set_defaults(fn=cmd_triggers)

    q = sub.add_parser('haptics-test')
    q.add_argument('kind', nargs='?', default='thump', choices=('thump', 'click', 'sweep'))
    q.add_argument('--repeat', type=int, default=1)
    q.set_defaults(fn=cmd_haptics_test)

    q = sub.add_parser('speaker')
    q.add_argument('on', choices=('on', 'off'))
    q.add_argument('--volume', type=int)
    q.add_argument('--preamp', type=int)
    q.add_argument('--output', choices=('扬声器', '耳机'))
    q.set_defaults(fn=cmd_speaker)

    sub.add_parser('bridge').set_defaults(fn=cmd_bridge)

    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == '__main__':
    raise SystemExit(main())
