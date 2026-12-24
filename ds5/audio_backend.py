"""Audio backend abstraction: Pulse protocol, native PipeWire, direct ALSA.

Primary path is the Pulse-compatible protocol (libpulse CLI tools), which
works with both PulseAudio and pipewire-pulse (including Ubuntu 22.04 and
modern PipeWire desktops).  Native PipeWire is used as a fallback when no
Pulse-compatible server is available; direct ALSA playback is the final
fallback for systems with no audio server at all.
"""
from __future__ import annotations

from . import audio as audio_mod
from . import audio_capture as _audio_capture
from . import audio_capture  # noqa: F401  (module alias for tests/tools)
from .audio import AudioError
from .audio_probe import Capability, probe_audio


def open_pulse_monitor_policy(*args, **kwargs):
    """Delegate to the capture policy helper (patchable seam)."""
    return _audio_capture.open_pulse_monitor_policy(*args, **kwargs)


def open_pure_pipewire_monitor(*args, **kwargs):
    """Delegate to the capture policy helper (patchable seam)."""
    return _audio_capture.open_pure_pipewire_monitor(*args, **kwargs)


def _pulse_monitor_available(probe):
    """Whether the probe reports a usable local Pulse monitor path."""
    try:
        cap = probe.capability('monitor')
    except Exception:
        return False
    if not getattr(cap, 'ok', False):
        return False
    for attr in ('pulse_connected', 'pulse_local', 'pulse_list_ok'):
        if hasattr(probe, attr) and not bool(getattr(probe, attr)):
            return False
    has_tool = getattr(probe, 'has_tool', None)
    if callable(has_tool):
        try:
            if not has_tool('pactl') or not has_tool('parec'):
                return False
        except Exception:
            return False
    return True


def _pulse_error_is_recoverable(exc):
    """Whether a Pulse null-sink failure may be retried via native PipeWire.

    Safety errors (invalid arguments, a name owned by another module/sink)
    must never fall through to code that could destroy an unrelated node.
    """
    if not isinstance(exc, AudioError):
        return False
    message = str(exc).lower()
    unsafe = (
        'invalid virtual sink',
        'already used by another module',
        'already in use',
        'permission denied',
        'access denied',
        'not permitted',
    )
    if any(token in message for token in unsafe):
        return False
    if isinstance(exc, audio_mod.PulseNullSinkUnavailable):
        return True
    recoverable = (
        'module-null-sink',
        'load-module',
        'did not return a module id',
        'did not appear in pulseaudio',
        'did not appear in pipewire',
    )
    return any(token in message for token in recoverable)


class AudioBackend:
    """Common backend interface with explicit capability reporting."""

    name = 'base'

    def __init__(self, probe, tuning=None):
        self.probe = probe
        self.tuning = tuning or audio_mod.AudioTuning()

    @property
    def capabilities(self):
        return self.probe.capabilities

    def capability(self, name):
        return self.probe.capability(name)

    def find_sink(self, card):
        raise NotImplementedError

    def find_source(self, card):
        raise NotImplementedError

    def default_sink(self):
        return None

    def list_sinks(self):
        return []

    def set_default_sink(self, sink_name):
        return False

    def sink_channels(self, sink_name):
        return 2

    def open_output(self, card, sink=None):
        raise NotImplementedError

    def open_monitor(self, sink=None):
        raise AudioError('当前音频后端不支持系统音频监听')

    def monitor_policy_capability(self, policy='legacy'):
        """Capability for a capture policy without changing legacy ``monitor``."""

        def probe_cap(name):
            try:
                cap = self.probe.capability(name)
            except Exception:
                cap = None
            if cap is None:
                return Capability(False, '未知能力')
            return cap

        policy = str(policy or 'legacy').strip().lower()
        if policy in ('legacy', 'pulse'):
            return probe_cap('monitor')
        if policy == 'pipewire':
            return probe_cap('monitor_pipewire')
        if policy == 'auto':
            pulse_cap = probe_cap('monitor')
            pw_cap = probe_cap('monitor_pipewire')
            if pulse_cap.ok:
                return pulse_cap
            if pw_cap.ok:
                return pw_cap
            reason = '; '.join(
                part for part in (
                    getattr(pulse_cap, 'reason', ''),
                    getattr(pw_cap, 'reason', '')) if part)
            return Capability(False, reason or '系统音频监听不可用')
        return probe_cap('monitor')

    def open_monitor_policy(self, sink=None, *, policy='legacy', tuning=None,
                            default_sink=''):
        """Open a monitor tap according to an ADR-0017 capture policy."""
        policy = str(policy or 'legacy').strip().lower()
        if policy == 'legacy':
            return self.open_monitor(sink)
        # Backends without native monitor support (e.g. direct ALSA) keep
        # their legacy error for every policy.
        return self.open_monitor(sink)

    def create_virtual_sink(self, name, description=None, channels=2):
        raise AudioError('当前音频后端不支持虚拟麦克风')

    def sink_volume(self, sink_name):
        return 1.0, False

    def set_sink_volume(self, sink_name, percent=100):
        return False


class PulseBackend(AudioBackend):
    """PulseAudio or pipewire-pulse via pactl/parec/pacat."""

    name = 'pulse'

    def find_sink(self, card):
        return audio_mod.find_pulse_sink_for_card(card)

    def find_source(self, card):
        return audio_mod.find_pulse_source_for_card(card)

    def default_sink(self):
        return audio_mod.pactl_default_sink()

    def list_sinks(self):
        return audio_mod.list_pulse_sinks()

    def set_default_sink(self, sink_name):
        return audio_mod.set_pulse_default_sink(sink_name)

    def sink_channels(self, sink_name):
        return audio_mod.pulse_sink_channels(sink_name)

    def set_sink_volume(self, sink_name, percent=100):
        return audio_mod.set_pulse_sink_volume(sink_name, percent)

    def open_output(self, card, sink=None):
        errors = []
        if sink:
            sink = audio_mod.validate_sink_target(sink)
        if sink and self.probe.has_tool('pacat'):
            out = None
            try:
                out_kwargs = {'transport': 'pulse'}
                if (self.tuning.output_latency_ms
                        != audio_mod.AUDIO_LATENCY_MS):
                    out_kwargs['latency_ms'] = self.tuning.output_latency_ms
                out = audio_mod.PwOut(sink, **out_kwargs)
                out.open()
                return out
            except Exception as exc:
                if out is not None:
                    try:
                        out.close()
                    except Exception:
                        pass
                errors.append(f'Pulse 输出 {sink}: {exc}')
        elif not sink:
            errors.append('未找到与手柄对应的 Pulse sink')
        elif not self.probe.has_tool('pacat'):
            errors.append('缺少 pacat')
        try:
            card_index = card.get('index') if isinstance(card, dict) else card
            out = audio_mod.AlsaOut(card=card_index)
            out.open()
            return out
        except Exception as exc:
            errors.append(f'ALSA 直连: {exc}')
        reason = self.probe.capability('output').reason
        raise AudioError('; '.join(x for x in errors if x) or reason
                         or '无法打开音频输出')

    def open_monitor(self, sink=None):
        cap = self.probe.capability('monitor')
        if not cap.ok:
            raise AudioError(cap.reason or '系统音频监听不可用')
        default = self.default_sink()
        if not default:
            raise AudioError('无法确定默认输出 sink（系统音频监听不可用）')
        plan = audio_mod.resolve_monitor_plan(
            sink, default, self.sink_channels)
        source = plan.target + '.monitor'
        kwargs = dict(
            source=source, channels=plan.channels, backend='parec',
            fallback=False)
        if plan.channel_map is not None:
            kwargs['channel_map'] = plan.channel_map
        if (self.tuning.capture_latency_ms != audio_mod.AUDIO_LATENCY_MS
                or self.tuning.capture_process_time_ms
                != audio_mod.AUDIO_PROCESS_TIME_MS):
            kwargs['latency_ms'] = self.tuning.capture_latency_ms
            kwargs['process_time_ms'] = self.tuning.capture_process_time_ms
        tap = audio_mod.MonitorTap(**kwargs)
        tap.start()
        return tap

    def open_monitor_policy(self, sink=None, *, policy='legacy', tuning=None,
                            default_sink=''):
        policy = str(policy or 'legacy').strip().lower()
        if policy == 'legacy':
            return self.open_monitor(sink)
        active_tuning = tuning if tuning is not None else self.tuning
        if policy in ('pulse', 'auto'):
            pulse_default = default_sink or self.default_sink()
            if policy == 'pulse':
                return open_pulse_monitor_policy(
                    self.probe, sink, active_tuning,
                    default_sink=pulse_default,
                    sink_channels_fn=audio_mod.pulse_sink_channels)
            try:
                return open_pulse_monitor_policy(
                    self.probe, sink, active_tuning,
                    default_sink=pulse_default,
                    sink_channels_fn=audio_mod.pulse_sink_channels)
            except Exception:
                if not self.monitor_policy_capability('pipewire').ok:
                    raise
                return open_pure_pipewire_monitor(
                    self.probe, sink, active_tuning)
        if policy == 'pipewire':
            return open_pure_pipewire_monitor(
                self.probe, sink, active_tuning)
        return self.open_monitor(sink)

    def create_virtual_sink(self, name, description=None, channels=2):
        cap = self.probe.capability('virtual_mic')
        if not cap.ok:
            raise AudioError(cap.reason or '虚拟麦克风不可用')
        name = audio_mod.validate_virtual_sink_name(name)
        channels = audio_mod.validate_virtual_sink_spec(name, channels)
        try:
            handle = audio_mod.create_pulse_null_sink(
                name, description=description, channels=channels)
        except Exception as exc:
            if not _pulse_error_is_recoverable(exc):
                raise
            # pipewire-pulse may reject module-null-sink in unusual setups;
            # fall back to the native PipeWire null sink when available.
            if not (self.probe.pipewire_connected
                    and self.probe.has_tool('pw-cli')):
                raise
            try:
                existing = audio_mod.pw_node_id_by_name(name)
                if (existing is not None
                        and not audio_mod.pw_node_is_managed_null_sink(
                            name, existing, description=description)):
                    raise AudioError(
                        f'virtual sink name {name} is already in use')
                node_id = audio_mod.create_null_sink(
                    name, description=description, channels=channels)
                handle = audio_mod.PipeWireVirtualSink(name, node_id)
            except Exception as fallback_exc:
                raise AudioError(
                    f'{exc}; PipeWire 原生回退失败: {fallback_exc}') from fallback_exc
        return handle

    def sink_volume(self, sink_name):
        return audio_mod.sink_volume(sink_name)


class PipeWireBackend(AudioBackend):
    """Native PipeWire fallback (no pipewire-pulse required)."""

    name = 'pipewire'

    def find_sink(self, card):
        return audio_mod.find_sink_for_card(card)

    def find_source(self, card):
        return audio_mod.find_source_for_card(card)

    def default_sink(self):
        if self.probe.pulse_connected and self.probe.pulse_local:
            try:
                return audio_mod.pactl_default_sink()
            except Exception:
                return None
        return None

    def list_sinks(self):
        if (self.probe.pulse_connected and self.probe.pulse_local
                and self.probe.has_tool('pactl')):
            return audio_mod.list_pulse_sinks()
        return []

    def set_default_sink(self, sink_name):
        if not (self.probe.pulse_connected and self.probe.pulse_local
                and self.probe.has_tool('pactl')):
            return False
        return audio_mod.set_pulse_default_sink(sink_name)

    def sink_channels(self, sink_name):
        if (self.probe.pulse_local and self.probe.has_tool('pactl')):
            return audio_mod.pulse_sink_channels(sink_name)
        return 2

    def set_sink_volume(self, sink_name, percent=100):
        if not (self.probe.pulse_local and self.probe.has_tool('pactl')):
            return False
        return audio_mod.set_pulse_sink_volume(sink_name, percent)

    def open_output(self, card, sink=None):
        if sink is None and card is not None:
            sink = self.find_sink(card)
        if sink:
            sink = audio_mod.validate_sink_target(sink)
        errors = []
        if sink and self.probe.has_tool('pw-cat') and self.probe.pw_cat_raw:
            out = None
            try:
                out_kwargs = {'transport': 'pipewire'}
                if (self.tuning.output_latency_ms
                        != audio_mod.AUDIO_LATENCY_MS):
                    out_kwargs['latency_ms'] = self.tuning.output_latency_ms
                out = audio_mod.PwOut(sink, **out_kwargs)
                out.open()
                return out
            except Exception as exc:
                if out is not None:
                    try:
                        out.close()
                    except Exception:
                        pass
                errors.append(f'PipeWire 输出 {sink}: {exc}')
        elif not sink:
            errors.append('未找到与手柄对应的 PipeWire sink')
        elif not (self.probe.has_tool('pw-cat') and self.probe.pw_cat_raw):
            errors.append('缺少支持 --raw/-P 的 pw-cat')
        try:
            card_index = card.get('index') if isinstance(card, dict) else card
            out = audio_mod.AlsaOut(card=card_index)
            out.open()
            return out
        except Exception as exc:
            errors.append(f'ALSA 直连: {exc}')
        reason = self.probe.capability('output').reason
        raise AudioError('; '.join(x for x in errors if x) or reason
                         or '无法打开音频输出')

    def open_monitor(self, sink=None):
        if (self.probe.pulse_connected and self.probe.pulse_local
                and self.probe.pulse_list_ok
                and self.probe.has_tool('pactl')
                and self.probe.has_tool('parec')):
            return PulseBackend(self.probe, self.tuning).open_monitor(sink)
        cap = self.probe.capability('monitor')
        raise AudioError(cap.reason or '纯 PipeWire 原生系统监听暂不支持')

    def open_monitor_policy(self, sink=None, *, policy='legacy', tuning=None,
                            default_sink=''):
        policy = str(policy or 'legacy').strip().lower()
        if policy == 'legacy':
            return self.open_monitor(sink)
        active_tuning = tuning if tuning is not None else self.tuning
        if policy == 'pulse':
            return open_pulse_monitor_policy(
                self.probe, sink, active_tuning,
                default_sink=default_sink or self.default_sink(),
                sink_channels_fn=audio_mod.pulse_sink_channels)
        if policy == 'pipewire':
            return open_pure_pipewire_monitor(
                self.probe, sink, active_tuning)
        if policy == 'auto':
            if _pulse_monitor_available(self.probe):
                pulse_default = default_sink or self.default_sink()
                try:
                    return open_pulse_monitor_policy(
                        self.probe, sink, active_tuning,
                        default_sink=pulse_default,
                        sink_channels_fn=audio_mod.pulse_sink_channels)
                except Exception:
                    # PipeWireBackend always has pure PipeWire as the
                    # alternate capture mode; fall back exactly once.
                    return open_pure_pipewire_monitor(
                        self.probe, sink, active_tuning)
            return open_pure_pipewire_monitor(
                self.probe, sink, active_tuning)
        return self.open_monitor(sink)

    def create_virtual_sink(self, name, description=None, channels=2):
        cap = self.probe.capability('virtual_mic')
        if not cap.ok:
            raise AudioError(cap.reason or '虚拟麦克风不可用')
        name = audio_mod.validate_virtual_sink_name(name)
        channels = audio_mod.validate_virtual_sink_spec(name, channels)
        node_id = audio_mod.create_null_sink(
            name, description=description, channels=channels,
            confirm_sink=False)
        return audio_mod.PipeWireVirtualSink(name, node_id)

    def sink_volume(self, sink_name):
        if (self.probe.pulse_connected and self.probe.pulse_local
                and self.probe.has_tool('pactl')):
            return audio_mod.sink_volume(sink_name)
        return 1.0, False


class AlsaBackend(AudioBackend):
    """Direct ALSA playback fallback (no audio server required)."""

    name = 'alsa'

    def find_sink(self, card):
        return None

    def find_source(self, card):
        return None

    def open_output(self, card, sink=None):
        card_index = card.get('index') if isinstance(card, dict) else card
        out = audio_mod.AlsaOut(card=card_index)
        out.open()
        return out

    def open_monitor(self, sink=None):
        cap = self.probe.capability('monitor')
        raise AudioError(cap.reason or '无音频服务器，系统音频监听不可用')

    def create_virtual_sink(self, name, description=None, channels=2):
        cap = self.probe.capability('virtual_mic')
        raise AudioError(cap.reason or '无音频服务器，虚拟麦克风不可用')


def select_backend(env=None, probe=None, tuning=None):
    """Pick the best available backend without user configuration."""
    probe = probe or probe_audio(env)
    tuning = tuning or audio_mod.AudioTuning()
    if (probe.pulse_connected and probe.pulse_local and probe.pulse_list_ok
            and probe.has_tool('pactl') and probe.has_tool('pacat')):
        return PulseBackend(probe, tuning)
    if (probe.pipewire_connected and probe.pw_cat_raw
            and probe.has_tool('pw-cat')
            and (probe.has_tool('pw-dump') or probe.has_tool('pw-cli'))):
        return PipeWireBackend(probe, tuning)
    return AlsaBackend(probe, tuning)
