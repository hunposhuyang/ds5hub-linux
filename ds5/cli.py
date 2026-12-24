"""Command line interface for debugging the DualSense stack."""
import argparse
import time

from . import __version__
from .config import Config
from .device import enumerate_devices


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
        getter = getattr(eng, 'runtime_status', None)
        if callable(getter):
            overview = getter().overview()
        else:
            from .runtime_status import RuntimeStatus
            overview = RuntimeStatus.from_engine_like(eng).overview()
        device = overview.get('device') or {}
        audio = overview.get('audio') or {}
        mic = overview.get('mic') or {}
        print('device:', device.get('path'), 'bus:', device.get('bus'))
        print('battery:', device.get('battery'))
        print('audio:', audio.get('available'), 'haptics:',
              audio.get('haptics'), 'mic:', mic.get('active'))
        if overview.get('error'):
            print('error:', overview['error'])
    finally:
        eng.stop()
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog='ds5ctl')
    p.add_argument(
        '--version', action='version', version=f'%(prog)s {__version__}')
    sub = p.add_subparsers(dest='cmd', required=True)

    sub.add_parser('devices').set_defaults(fn=cmd_devices)

    q = sub.add_parser('status')
    q.set_defaults(fn=cmd_status)

    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == '__main__':
    raise SystemExit(main())
