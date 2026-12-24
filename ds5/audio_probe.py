"""Standard-library-only probe of the host audio stack.

Detects which audio transports are actually usable instead of only checking
whether CLI tools are installed:

* Pulse-compatible protocol via ``pactl`` (PulseAudio or pipewire-pulse)
* Native PipeWire via ``pw-dump``/``pw-cli`` and raw-capable ``pw-cat``
* Direct ALSA playback via /dev/snd

The module intentionally avoids numpy/scipy so ``ds5.envcheck`` can run
without the Python audio/DSP dependencies installed.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field

from .audio_env import STRIPPED_ENV_KEYS, host_env

AUDIO_TOOLS = ('pactl', 'parec', 'pacat', 'pw-cli', 'pw-dump', 'pw-cat')
SND_DIR = '/dev/snd'


@dataclass(frozen=True)
class Capability:
    ok: bool
    reason: str = ''


@dataclass(frozen=True)
class AudioProbe:
    server: str = 'none'              # pulseaudio | pipewire-pulse | pipewire | alsa | none
    pulse_connected: bool = False
    pulse_server_name: str = ''
    pulse_local: bool = False
    pulse_list_ok: bool = True
    remote_pulse: bool = False
    pipewire_connected: bool = False
    remote_pipewire: bool = False
    pw_cat_raw: bool = False
    tools: dict = field(default_factory=dict)
    tool_paths: dict = field(default_factory=dict)
    capabilities: dict = field(default_factory=dict)

    def capability(self, name):
        return self.capabilities.get(name) or Capability(False, '未知能力')

    def has_tool(self, name):
        return bool(self.tools.get(name))

    def server_label(self):
        names = {
            'pulseaudio': 'PulseAudio',
            'pipewire-pulse': 'PipeWire (pipewire-pulse)',
            'pipewire': 'PipeWire 原生',
            'alsa': 'ALSA 直连（无音频服务器）',
            'none': '未检测到音频服务',
        }
        label = names.get(self.server, self.server)
        if self.remote_pulse:
            label += '（PULSE_SERVER 远程）'
        if self.remote_pipewire:
            label += '（PIPEWIRE_REMOTE 远程）'
        return label


def _exec_probe(cmd, env, timeout=2.0):
    """Run one of the fixed read-only probe commands with literal argv."""
    key = tuple(str(part) for part in cmd)
    try:
        if key == ('pactl', 'info'):
            proc = subprocess.run(
                ['pactl', 'info'], shell=False, capture_output=True,
                text=True, errors='replace', timeout=timeout, env=env)
        elif key == ('pactl', '-f', 'json', 'list', 'sinks'):
            proc = subprocess.run(
                ['pactl', '-f', 'json', 'list', 'sinks'], shell=False,
                capture_output=True, text=True, errors='replace', timeout=timeout, env=env)
        elif key == ('pactl', 'list', 'sinks'):
            proc = subprocess.run(
                ['pactl', 'list', 'sinks'], shell=False, capture_output=True,
                text=True, errors='replace', timeout=timeout, env=env)
        elif key == ('pw-dump',):
            proc = subprocess.run(
                ['pw-dump'], shell=False, capture_output=True,
                text=True, errors='replace', timeout=timeout, env=env)
        elif key == ('pw-cli', 'ls', 'Node'):
            proc = subprocess.run(
                ['pw-cli', 'ls', 'Node'], shell=False, capture_output=True,
                text=True, errors='replace', timeout=timeout, env=env)
        elif key == ('pw-cat', '--help'):
            proc = subprocess.run(
                ['pw-cat', '--help'], shell=False, capture_output=True,
                text=True, errors='replace', timeout=timeout, env=env)
        else:
            return 1, '', 'unsupported probe command'
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError:
        return 127, '', f'{key[0]}: not found'
    except subprocess.TimeoutExpired:
        return 124, '', f'{key[0]}: timed out'
    except OSError as exc:
        return 1, '', str(exc)


def _parse_server_name(output):
    for line in (output or '').splitlines():
        m = re.match(r'^\s*Server Name\s*:\s*(.*)$', line, re.IGNORECASE)
        if m:
            return m.group(1).strip()
    return ''


def _server_value_is_local(value, env):
    if not value:
        return True
    runtime_dir = str(env.get('XDG_RUNTIME_DIR') or '')
    local_paths = set()
    if runtime_dir:
        local_paths.add(os.path.normpath(os.path.join(runtime_dir, 'pulse', 'native')))
    uid = os.getuid() if hasattr(os, 'getuid') else None
    if uid is not None:
        local_paths.add(os.path.normpath(f'/run/user/{uid}/pulse/native'))
    local_paths.update({'/var/run/pulse/native', '/run/pulse/native'})

    for token in value.split():
        token = token.strip()
        if not token:
            continue
        low = token.lower()
        if low.startswith('unix:'):
            path = token[5:]
            if path.startswith('/') and os.path.normpath(path) not in local_paths:
                return False
            continue
        if token.startswith('/'):
            if os.path.normpath(token) not in local_paths:
                return False
            continue
        if low.startswith('tcp:') or low.startswith('tcp6:'):
            target = token.split(':', 1)[1]
            if target.startswith('['):
                end = target.find(']')
                host = target[1:end] if end != -1 else target
            elif ':' in target and target.rsplit(':', 1)[1].isdigit():
                host = target.rsplit(':', 1)[0]
            else:
                host = target
            if host not in ('localhost', '127.0.0.1', '::1'):
                return False
            continue
        if low in ('localhost', '127.0.0.1', '[::1]', '::1'):
            continue
        return False
    return True


def _client_conf_default_server(env):
    candidates = []
    custom = str(env.get('PULSE_CLIENTCONFIG') or '').strip()
    if custom:
        candidates.append(custom)
    else:
        xdg = str(env.get('XDG_CONFIG_HOME') or '').strip()
        if xdg:
            candidates.append(os.path.join(xdg, 'pulse', 'client.conf'))
        home = str(env.get('HOME') or '').strip()
        if home:
            candidates.append(os.path.join(home, '.config', 'pulse', 'client.conf'))
    for path in candidates:
        try:
            with open(path, 'r', encoding='utf-8', errors='replace') as handle:
                for raw in handle:
                    line = raw.split('#', 1)[0].strip()
                    if '=' not in line:
                        continue
                    key, value = line.split('=', 1)
                    if key.strip().lower() == 'default-server':
                        return value.strip().strip('"').strip("'")
        except OSError:
            continue
    return ''


def _pulse_server_is_local(env):
    """Return False when PULSE_SERVER/client.conf points to a remote endpoint."""
    value = str(env.get('PULSE_SERVER') or '').strip()
    if not value:
        value = _client_conf_default_server(env)
    return _server_value_is_local(value, env)


def _supports_raw(help_text):
    text = help_text or ''
    has_raw = re.search(r'(?:^|[\s,])--raw(?:\s|,|=|$)', text) is not None
    has_properties = (
        re.search(r'(?:^|[\s,])--properties(?:\s|,|=|$)', text) is not None
        or re.search(r'(?:^|[\s,])-P(?:\s|,|=|$)', text) is not None)
    return bool(has_raw and has_properties)


def probe_audio(env=None, *, resolve=None, run=None, snd_dir=None):
    """Probe actual audio service connectivity and usable capabilities."""
    base_env = host_env(env)
    if resolve is None:
        def resolve(name):
            return shutil.which(name, path=base_env.get('PATH'))

    def run_command(cmd, timeout=2.0):
        if run is not None:
            return run(cmd, timeout=timeout)
        return _exec_probe(cmd, base_env, timeout=timeout)

    tool_paths = {}
    tools = {}
    for name in AUDIO_TOOLS:
        try:
            path = resolve(name)
        except Exception:
            path = None
        tools[name] = bool(path)
        tool_paths[name] = str(path) if path else ''

    pulse_connected = False
    pulse_server_name = ''
    if tools['pactl']:
        rc, out, _ = run_command(['pactl', 'info'], timeout=2.0)
        if rc == 0:
            pulse_connected = True
            pulse_server_name = _parse_server_name(out)
    remote_pulse = not _pulse_server_is_local(base_env)
    pulse_local = bool(pulse_connected and not remote_pulse)
    pulse_list_ok = False
    if pulse_connected:
        rc, out, _ = run_command(
            ['pactl', '-f', 'json', 'list', 'sinks'], timeout=2.0)
        if rc == 0:
            try:
                pulse_list_ok = isinstance(json.loads(out), list)
            except Exception:
                pulse_list_ok = False
        if not pulse_list_ok:
            rc, _, _ = run_command(['pactl', 'list', 'sinks'], timeout=2.0)
            pulse_list_ok = rc == 0

    remote_pipewire = bool(str(base_env.get('PIPEWIRE_REMOTE') or '').strip())
    pipewire_connected = False
    if not remote_pipewire:
        if tools['pw-dump']:
            rc, _, _ = run_command(['pw-dump'], timeout=3.0)
            pipewire_connected = rc == 0
        if not pipewire_connected and tools['pw-cli']:
            rc, _, _ = run_command(['pw-cli', 'ls', 'Node'], timeout=2.0)
            pipewire_connected = rc == 0

    pw_cat_raw = False
    if tools['pw-cat']:
        rc, out, err = run_command(['pw-cat', '--help'], timeout=2.0)
        pw_cat_raw = bool(rc == 0 and _supports_raw(f'{out}\n{err}'))

    alsa_present = os.path.isdir(SND_DIR if snd_dir is None else snd_dir)

    if pulse_connected:
        server = ('pipewire-pulse'
                  if 'pipewire' in pulse_server_name.lower() else 'pulseaudio')
    elif pipewire_connected:
        server = 'pipewire'
    elif alsa_present:
        server = 'alsa'
    else:
        server = 'none'

    def pulse_reason(missing=()):
        if remote_pulse:
            return 'PULSE_SERVER 指向远程服务，无法作用于本地设备'
        if not pulse_connected:
            return '未连接到 PulseAudio/PipeWire-Pulse 服务'
        if not pulse_local:
            return 'Pulse 服务不是本地连接'
        if not pulse_list_ok:
            return 'pactl 无法枚举音频端点'
        missing = [name for name in missing if not tools.get(name)]
        if missing:
            return '缺少命令: ' + '、'.join(missing)
        return 'Pulse 协议不可用'

    capabilities = {}

    # Playback output.
    if (pulse_connected and pulse_local and pulse_list_ok
            and tools['pactl'] and tools['pacat']):
        capabilities['output'] = Capability(True, 'Pulse 协议输出')
    elif pipewire_connected and tools['pw-cat'] and pw_cat_raw:
        capabilities['output'] = Capability(True, 'PipeWire 原生输出')
    elif alsa_present:
        capabilities['output'] = Capability(True, 'ALSA 直连输出（需声卡空闲）')
    else:
        if pulse_connected and pulse_local:
            reason = pulse_reason(('pactl', 'pacat'))
        elif remote_pulse:
            reason = 'PULSE_SERVER 指向远程服务，无法作用于本地设备'
        elif remote_pipewire:
            reason = 'PIPEWIRE_REMOTE 指向远程 PipeWire 服务'
        elif pipewire_connected:
            reason = '缺少支持 --raw/-P 的 pw-cat'
        else:
            reason = '未检测到音频服务器或 /dev/snd'
        capabilities['output'] = Capability(False, reason)

    # System audio monitor capture.
    if (pulse_connected and pulse_local and pulse_list_ok
            and tools['pactl'] and tools['parec']):
        capabilities['monitor'] = Capability(True, 'Pulse 监听采集 (parec)')
    else:
        if pulse_connected and pulse_local:
            reason = pulse_reason(('pactl', 'parec'))
        elif remote_pulse:
            reason = 'PULSE_SERVER 指向远程服务，无法捕获本地监听'
        elif remote_pipewire:
            reason = 'PIPEWIRE_REMOTE 指向远程 PipeWire 服务'
        elif pipewire_connected:
            reason = '纯 PipeWire 原生系统监听暂不支持（需要 pipewire-pulse）'
        else:
            reason = '未连接到 PulseAudio/PipeWire-Pulse（纯 ALSA 无系统监听）'
        capabilities['monitor'] = Capability(False, reason)

    # Opt-in pure PipeWire system monitor capture (ADR-0017).  The legacy
    # ``monitor`` key above stays unchanged; this key is never reported as
    # working out-of-the-box by envcheck.
    if (pipewire_connected and pw_cat_raw and tools['pw-cat']
            and (tools['pw-cli'] or tools['pw-dump'])):
        capabilities['monitor_pipewire'] = Capability(
            True, '纯 PipeWire 原生监听（opt-in；真机 4 声道仍待验证）')
    else:
        if remote_pipewire:
            reason = 'PIPEWIRE_REMOTE 指向远程 PipeWire 服务'
        elif not pipewire_connected:
            reason = '未连接到 PipeWire 原生服务'
        elif not tools['pw-cat']:
            reason = '缺少命令: pw-cat'
        elif not pw_cat_raw:
            reason = '缺少支持 --raw/-P 的 pw-cat'
        elif not (tools['pw-cli'] or tools['pw-dump']):
            reason = '缺少 pw-cli/pw-dump'
        else:
            reason = '纯 PipeWire 原生系统监听不可用'
        capabilities['monitor_pipewire'] = Capability(False, reason)

    # Virtual denoised microphone source.
    if (pulse_connected and pulse_local and pulse_list_ok
            and tools['pactl'] and tools['parec'] and tools['pacat']):
        capabilities['virtual_mic'] = Capability(
            True, 'Pulse 虚拟 sink (module-null-sink)')
    elif (pipewire_connected and tools['pw-cli'] and tools['pw-dump']
          and tools['pw-cat'] and pw_cat_raw):
        capabilities['virtual_mic'] = Capability(
            True, 'PipeWire 原生虚拟 sink (pw-cli + pw-cat)')
    else:
        if pulse_connected and pulse_local:
            reason = pulse_reason(('pactl', 'parec', 'pacat'))
        elif remote_pulse:
            reason = 'PULSE_SERVER 指向远程服务，无法创建本地虚拟麦克风'
        elif remote_pipewire:
            reason = 'PIPEWIRE_REMOTE 指向远程 PipeWire 服务'
        elif pipewire_connected:
            reason = '缺少 pw-cli/pw-dump 或支持 --raw/-P 的 pw-cat'
        else:
            reason = '未连接到音频服务器（纯 ALSA 无法创建虚拟麦克风）'
        capabilities['virtual_mic'] = Capability(False, reason)

    # Sink volume compensation / stream pinning.
    if pulse_connected and pulse_local and pulse_list_ok and tools['pactl']:
        capabilities['volume'] = Capability(True, 'Pulse 音量与流重定位')
    else:
        if pulse_connected and pulse_local:
            reason = pulse_reason(('pactl',))
        elif remote_pulse:
            reason = 'PULSE_SERVER 指向远程服务'
        elif remote_pipewire:
            reason = 'PIPEWIRE_REMOTE 指向远程 PipeWire 服务'
        else:
            reason = '未连接到 PulseAudio/PipeWire-Pulse'
        capabilities['volume'] = Capability(False, reason)

    return AudioProbe(
        server=server,
        pulse_connected=pulse_connected,
        pulse_server_name=pulse_server_name,
        pulse_local=pulse_local,
        pulse_list_ok=pulse_list_ok,
        remote_pulse=remote_pulse,
        pipewire_connected=pipewire_connected,
        remote_pipewire=remote_pipewire,
        pw_cat_raw=pw_cat_raw,
        tools=tools,
        tool_paths=tool_paths,
        capabilities=capabilities,
    )
