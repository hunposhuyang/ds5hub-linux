"""Command line interface for debugging the DualSense stack."""
import argparse
import json
import math
import time

from . import __version__
from .config import Config
from .device import enumerate_devices

WAVEFORM_PLAY_DEFAULT_DURATION_MS = 3000.0
WAVEFORM_PLAY_READY_TIMEOUT = 2.0
WAVEFORM_PLAY_READY_POLL = 0.05


def _emit_json(payload):
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def _waveform_cli_error(code, message):
    return {
        'ok': False,
        'error': str(code),
        'message': str(message or code),
    }


class _WaveformCliError(Exception):
    def __init__(self, code, message=''):
        self.code = str(code)
        self.message = message or self.code
        super().__init__(self.message)


def _config_value(cfg, key, default):
    try:
        value = cfg.get(key, default)
        sanitize = getattr(cfg, 'sanitize', None)
        if callable(sanitize):
            return sanitize(key, value)
        return value
    except Exception:
        return default


def _waveform_config(cfg):
    def _int(key, default, lo, hi):
        value = _config_value(cfg, key, default)
        try:
            number = int(value)
        except (TypeError, ValueError, OverflowError):
            number = int(default)
        return max(lo, min(hi, number))

    def _float(key, default, lo, hi):
        value = _config_value(cfg, key, default)
        if isinstance(value, bool):
            number = float(default)
        else:
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError):
                number = float(default)
        if not math.isfinite(number):
            number = float(default)
        return max(lo, min(hi, number))

    return {
        'enabled': _config_value(
            cfg, 'haptic_waveform_enabled', False) is True,
        'bus_enabled': _config_value(
            cfg, 'waveform_bus_enabled', False) is True,
        'assets_dir': _config_value(cfg, 'haptic_assets_dir', ''),
        'max_file_bytes': _int(
            'haptic_asset_max_file_bytes', 16777216, 65536, 134217728),
        'max_duration_s': _float(
            'haptic_asset_max_duration_s', 30.0, 0.05, 120.0),
        'cache_bytes': _int(
            'haptic_asset_cache_bytes', 33554432, 1048576, 268435456),
        'max_files': _int('haptic_asset_max_files', 256, 1, 4096),
        'seed': _int('haptic_waveform_seed', 0, 0, 0xFFFFFFFF),
    }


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


def cmd_waveform_list(_args):
    """List manifest assets offline (never imports NumPy or Engine)."""
    cfg = Config()
    values = _waveform_config(cfg)
    if not values['enabled']:
        _emit_json(_waveform_cli_error(
            'asset_disabled',
            'haptic_waveform_enabled is not enabled'))
        return 1
    assets_dir = values['assets_dir']
    if not isinstance(assets_dir, str) or not assets_dir:
        _emit_json(_waveform_cli_error(
            'asset_dir_missing', 'haptic_assets_dir is not configured'))
        return 1
    try:
        from .haptic_assets import AssetError, HapticAssetLibrary
    except Exception as exc:
        _emit_json(_waveform_cli_error('asset_io_error', str(exc)))
        return 1
    library = None
    try:
        library = HapticAssetLibrary(
            assets_dir,
            max_file_bytes=values['max_file_bytes'],
            max_duration_s=values['max_duration_s'],
            cache_bytes=values['cache_bytes'],
            max_files=values['max_files'],
            default_seed=values['seed'])
        assets = library.list_assets()
    except AssetError as exc:
        _emit_json(_waveform_cli_error(exc.code, exc.message))
        return 1
    except Exception as exc:
        code = getattr(exc, 'code', None) or 'asset_io_error'
        message = getattr(exc, 'message', None) or str(exc) or code
        _emit_json(_waveform_cli_error(code, message))
        return 1
    finally:
        if library is not None:
            try:
                library.close()
            except Exception:
                pass
    _emit_json({'ok': True, 'assets': assets})
    return 0


def _wait_engine_ready(engine, timeout=None, poll=None):
    if timeout is None:
        timeout = WAVEFORM_PLAY_READY_TIMEOUT
    if poll is None:
        poll = WAVEFORM_PLAY_READY_POLL
    try:
        timeout = max(0.0, float(timeout))
    except (TypeError, ValueError, OverflowError):
        timeout = WAVEFORM_PLAY_READY_TIMEOUT
    try:
        poll = max(0.001, float(poll))
    except (TypeError, ValueError, OverflowError):
        poll = WAVEFORM_PLAY_READY_POLL
    deadline = time.monotonic() + timeout
    has_link_attr = hasattr(engine, 'link')
    while True:
        engine_status = getattr(engine, 'status', None)
        status_dict = (engine_status
                       if isinstance(engine_status, dict) else None)
        if getattr(engine, 'link', None) is not None:
            if status_dict is None or 'audio' not in status_dict:
                return True
            if status_dict.get('audio'):
                return True
        if status_dict is not None and status_dict.get('audio'):
            return True
        if not has_link_attr:
            status_fn = getattr(engine, 'waveform_status', None)
            if callable(status_fn):
                try:
                    status = status_fn()
                except Exception:
                    status = None
                if (isinstance(status, dict) and status.get('enabled')
                        and status.get('player_attached')):
                    return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll)


def _wait_waveform_duration(duration_ms):
    try:
        seconds = float(duration_ms) / 1000.0
    except (TypeError, ValueError, OverflowError):
        seconds = 0.0
    if not math.isfinite(seconds) or seconds <= 0.0:
        return
    deadline = time.monotonic() + seconds
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return
        time.sleep(min(remaining, 0.05))


def _waveform_play_kwargs(args):
    return {
        'variant': args.variant,
        'loop': bool(args.loop),
        'loop_start_frame': args.loop_start_frame,
        'loop_end_frame': args.loop_end_frame,
        'intensity': args.intensity,
        'pan': args.pan,
        'priority': args.priority,
        'fade_in_ms': args.fade_in_ms,
        'fade_out_ms': args.fade_out_ms,
        'seed': args.seed,
    }


def cmd_waveform_play(args):
    """Play one asset through a temporary foreground Engine.

    Configuration is read only (never modified).  The Engine is always
    stopped/closed and waveform playback is stopped on both success and
    failure.
    """
    cfg = Config()
    values = _waveform_config(cfg)
    if not values['enabled'] or not values['bus_enabled']:
        _emit_json(_waveform_cli_error(
            'asset_disabled',
            'haptic_waveform_enabled and waveform_bus_enabled are required'))
        return 1
    try:
        duration_ms = float(args.duration_ms)
    except (TypeError, ValueError, OverflowError):
        duration_ms = float('nan')
    if not math.isfinite(duration_ms) or duration_ms < 0.0:
        _emit_json(_waveform_cli_error(
            'invalid_argument', 'duration-ms must be a finite value >= 0'))
        return 1

    engine = None
    stop_called = False
    interrupted = False
    payload = None
    return_code = 1
    try:
        from .engine import Engine
        engine = Engine(cfg, manage_bridge=False)
        started = engine.start()
        if started is False:
            raise _WaveformCliError(
                'engine_start_failed', 'Engine.start() returned False')
        if not _wait_engine_ready(engine):
            status_error = getattr(engine, 'status', None)
            if isinstance(status_error, dict) and status_error.get('error'):
                message = str(status_error.get('error'))
            else:
                message = 'engine did not become ready before timeout'
            raise _WaveformCliError('engine_not_ready', message)
        play_result = engine.waveform_play(
            args.asset, **_waveform_play_kwargs(args))
        if not isinstance(play_result, dict):
            raise _WaveformCliError(
                'waveform_play_failed', 'unexpected waveform_play result')
        if not play_result.get('ok'):
            raise _WaveformCliError(
                play_result.get('error') or 'waveform_play_failed',
                play_result.get('message') or '')
        try:
            _wait_waveform_duration(duration_ms)
        except KeyboardInterrupt:
            interrupted = True
        stop_called = True
        try:
            stop_result = engine.waveform_stop_all()
        except Exception as exc:
            stop_result = {
                'ok': False,
                'error': 'waveform_stop_failed',
                'message': str(exc),
            }
        payload = {
            'ok': True,
            'asset': args.asset,
            'play_id': play_result.get('play_id'),
            'interrupted': bool(interrupted),
            'duration_ms': duration_ms,
            'stop': stop_result,
        }
        return_code = 0
    except _WaveformCliError as exc:
        payload = _waveform_cli_error(exc.code, exc.message)
    except KeyboardInterrupt:
        payload = _waveform_cli_error(
            'interrupted', 'waveform playback interrupted')
    except Exception as exc:
        code = getattr(exc, 'code', None) or 'waveform_cli_error'
        message = getattr(exc, 'message', None) or str(exc) or code
        payload = _waveform_cli_error(code, message)
    finally:
        if engine is not None:
            if not stop_called:
                stop_fn = getattr(engine, 'waveform_stop_all', None)
                if callable(stop_fn):
                    try:
                        stop_fn()
                    except Exception:
                        pass
            for name in ('stop', 'close'):
                fn = getattr(engine, name, None)
                if callable(fn):
                    try:
                        fn()
                    except Exception:
                        pass
    _emit_json(payload)
    return return_code


def cmd_waveform_stop(_args):
    """Explain that stop cannot control another process in 0.4.0.

    0.4.0 has no daemon or local IPC control channel, so a short-lived CLI
    invocation cannot stop playback owned by another process.  Use the UI or
    ``waveform play --duration-ms`` (Ctrl-C stops and cleans up) instead.
    """
    _emit_json(_waveform_cli_error(
        'waveform_cli_no_daemon',
        '0.4.0 has no daemon or local IPC; waveform playback is owned by '
        'the foreground process or the UI'))
    return 2


def cmd_waveform_status(_args):
    """Explain that status cannot query another process in 0.4.0.

    0.4.0 has no daemon or local IPC control channel, so a short-lived CLI
    invocation cannot query playback owned by another process.
    """
    _emit_json(_waveform_cli_error(
        'waveform_cli_no_daemon',
        '0.4.0 has no daemon or local IPC; use the UI waveform status or '
        'run waveform play in the foreground'))
    return 2


def main(argv=None):
    p = argparse.ArgumentParser(prog='ds5ctl')
    p.add_argument(
        '--version', action='version', version=f'%(prog)s {__version__}')
    sub = p.add_subparsers(dest='cmd', required=True)

    sub.add_parser('devices').set_defaults(fn=cmd_devices)

    q = sub.add_parser('status')
    q.set_defaults(fn=cmd_status)

    waveform = sub.add_parser(
        'waveform', help='local haptic waveform asset tools')
    waveform_sub = waveform.add_subparsers(
        dest='waveform_cmd', required=True)
    waveform_sub.add_parser(
        'list', help='offline manifest asset list (no Python deps)'
    ).set_defaults(fn=cmd_waveform_list)
    play = waveform_sub.add_parser(
        'play', help='play one asset in a temporary foreground Engine')
    play.add_argument('asset', metavar='ASSET')
    play.add_argument('--variant', default='default')
    play.add_argument('--loop', action='store_true')
    play.add_argument('--loop-start-frame', type=int, default=0)
    play.add_argument('--loop-end-frame', type=int, default=0)
    play.add_argument('--intensity', type=float, default=1.0)
    play.add_argument('--pan', type=float, default=0.0)
    play.add_argument('--priority', type=int, default=0)
    play.add_argument('--fade-in-ms', type=float, default=0.0)
    play.add_argument('--fade-out-ms', type=float, default=5.0)
    play.add_argument('--seed', type=int, default=None)
    play.add_argument(
        '--duration-ms', type=float,
        default=WAVEFORM_PLAY_DEFAULT_DURATION_MS)
    play.set_defaults(fn=cmd_waveform_play)
    waveform_sub.add_parser(
        'stop', help='stop playback (not available without a daemon)'
    ).set_defaults(fn=cmd_waveform_stop)
    waveform_sub.add_parser(
        'status', help='show waveform status (not available without a daemon)'
    ).set_defaults(fn=cmd_waveform_status)

    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == '__main__':
    raise SystemExit(main())
