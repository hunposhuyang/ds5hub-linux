"""Audio backend abstraction: Pulse protocol, native PipeWire, direct ALSA.

Primary path is the Pulse-compatible protocol (libpulse CLI tools), which
works with both PulseAudio and pipewire-pulse (including Ubuntu 22.04 and
modern PipeWire desktops).  Native PipeWire is used as a fallback when no
Pulse-compatible server is available; direct ALSA playback is the final
fallback for systems with no audio server at all.
"""
from __future__ import annotations

from . import audio as audio_mod
from .audio import AudioError
from .audio_probe import probe_audio


class AudioBackend:
    """Common backend interface with explicit capability reporting."""

    name = 'base'

    def __init__(self, probe):
        self.probe = probe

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
        rc, _, _ = audio_mod._run_cmd(
            ['pactl', 'set-sink-volume', sink_name, f'{int(percent)}%'],
            timeout=2.0)
        return rc == 0

    def open_output(self, card, sink=None):
        errors = []
        if sink and self.probe.has_tool('pacat'):
            out = None
            try:
                out = audio_mod.PwOut(sink, transport='pulse')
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
        if sink and default == sink:
            channels = 4 if self.sink_channels(sink) >= 4 else 2
            source = sink + '.monitor'
        else:
            channels = 2
            source = default + '.monitor'
        tap = audio_mod.MonitorTap(
            source=source, channels=channels, backend='parec', fallback=False)
        tap.start()
        return tap

    def create_virtual_sink(self, name, description=None, channels=2):
        cap = self.probe.capability('virtual_mic')
        if not cap.ok:
            raise AudioError(cap.reason or '虚拟麦克风不可用')
        try:
            return audio_mod.create_pulse_null_sink(
                name, description=description, channels=channels)
        except Exception as exc:
            # pipewire-pulse may reject module-null-sink in unusual setups;
            # fall back to the native PipeWire null sink when available.
            if (self.probe.pipewire_connected
                    and self.probe.has_tool('pw-cli')
                    and self.probe.has_tool('pw-dump')):
                try:
                    node_id = audio_mod.create_null_sink(
                        name, description=description, channels=channels)
                    return audio_mod.PipeWireVirtualSink(name, node_id)
                except Exception as fallback_exc:
                    raise AudioError(
                        f'{exc}; PipeWire 原生回退失败: {fallback_exc}') from fallback_exc
            raise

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
        rc, _, _ = audio_mod._run_cmd(
            ['pactl', 'set-sink-volume', sink_name, f'{int(percent)}%'],
            timeout=2.0)
        return rc == 0

    def open_output(self, card, sink=None):
        if sink is None and card is not None:
            sink = self.find_sink(card)
        errors = []
        if sink and self.probe.has_tool('pw-cat') and self.probe.pw_cat_raw:
            out = None
            try:
                out = audio_mod.PwOut(sink, transport='pipewire')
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
            return PulseBackend(self.probe).open_monitor(sink)
        cap = self.probe.capability('monitor')
        raise AudioError(cap.reason or '纯 PipeWire 原生系统监听暂不支持')

    def create_virtual_sink(self, name, description=None, channels=2):
        cap = self.probe.capability('virtual_mic')
        if not cap.ok:
            raise AudioError(cap.reason or '虚拟麦克风不可用')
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


def select_backend(env=None, probe=None):
    """Pick the best available backend without user configuration."""
    probe = probe or probe_audio(env)
    if (probe.pulse_connected and probe.pulse_local and probe.pulse_list_ok
            and probe.has_tool('pactl') and probe.has_tool('pacat')):
        return PulseBackend(probe)
    if (probe.pipewire_connected and probe.pw_cat_raw
            and probe.has_tool('pw-cat')
            and (probe.has_tool('pw-dump') or probe.has_tool('pw-cli'))):
        return PipeWireBackend(probe)
    return AlsaBackend(probe)
