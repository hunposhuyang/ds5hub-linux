"""Audio capture policy, monitor target/plan resolution and pure PipeWire.

This module intentionally depends only on the Python standard library.
``ds5.audio`` is imported lazily inside the helpers to avoid a circular
import and to keep the policy layer usable for offline tests/tools that do
not need the numpy-backed ALSA helpers.

The functions here are the single owner of:

* capture policy -> monitor target resolution (``resolve_monitor_target``),
* Pulse monitor plan resolution (``resolve_capture_monitor_plan``),
* opening a Pulse-compatible or pure PipeWire monitor tap
  (``open_pulse_monitor_policy`` / ``open_pure_pipewire_monitor``),
* the shared open/refresh target expression (``capture_default_sink``) and
  channel plan helper (``monitor_plan_for_mode``) used by Engine wiring.
"""
from __future__ import annotations

CAPTURE_POLICIES = ('legacy', 'auto', 'pulse', 'pipewire')
PURE_PW_4CH_CHANNEL_MAP = 'FL,FR,RL,RR'
_PULSE_MONITOR_SUFFIX = '.monitor'


def _audio():
    from . import audio
    return audio


def _strip_pulse_monitor_suffix(name):
    """Strip every trailing ``.monitor`` suffix from a Pulse sink name.

    Internal single owner for Pulse normalization; idempotent and handles
    ``foo`` / ``foo.monitor`` / ``foo.monitor.monitor`` -> ``foo``.
    """
    target = str(name or '').strip()
    while target.endswith(_PULSE_MONITOR_SUFFIX):
        target = target[:-len(_PULSE_MONITOR_SUFFIX)]
    return target


def _valid_target(target):
    if not isinstance(target, str):
        return False
    if not target or len(target) > 512 or target.startswith('-'):
        return False
    for ch in target:
        code = ord(ch)
        if ch.isspace() or code < 0x20 or code == 0x7f:
            return False
    return True


def resolve_monitor_target(mode, tuning, *, engine_sink=None,
                           routing_default='', pw_default=''):
    """Resolve the capture target for *mode* (``pulse`` or ``pipewire``).

    Priority for non-legacy policies is always
    ``capture_sink > engine_sink > mode default`` where the mode default is
    ``routing_default`` for Pulse and ``pw_default`` for pure PipeWire.
    ``tuning`` may be ``None``.  Pulse targets have all trailing ``.monitor``
    suffixes removed (loop/idempotent); PipeWire node names are kept verbatim.
    Empty or invalid targets return ``''``.
    """
    mode_text = str(mode or '').strip().lower()
    if mode_text not in ('pulse', 'pipewire'):
        return ''
    capture_sink = (
        getattr(tuning, 'capture_sink', '') if tuning is not None else '')
    mode_default = routing_default if mode_text == 'pulse' else pw_default
    target = ''
    for raw in (capture_sink, engine_sink, mode_default):
        if not isinstance(raw, str):
            continue
        text = raw.strip()
        if not text:
            continue
        if not _valid_target(text):
            return ''
        target = text
        break
    if not target:
        return ''
    if mode_text == 'pulse':
        target = _strip_pulse_monitor_suffix(target)
    if not target or not _valid_target(target):
        return ''
    return target


def resolve_capture_monitor_plan(target, *, sink_channels_fn=None):
    """Resolve channel plan for an explicit Pulse sink target.

    The target is used as both sink and default sink in
    ``audio.resolve_monitor_plan`` so an explicit target (for example
    ``self._sink`` or ``audio_capture_sink``) is never overwritten merely
    because it differs from the system default sink.
    """
    audio = _audio()
    AudioError = audio.AudioError
    target = str(target or '').strip()
    if not target:
        raise AudioError('无法确定默认输出 sink（系统音频监听不可用）')
    if target.endswith(_PULSE_MONITOR_SUFFIX):
        raise AudioError(
            f'采集目标必须是 sink 名称而不是 monitor 源: {target}')
    fn = sink_channels_fn or audio.pulse_sink_channels
    try:
        plan = audio.resolve_monitor_plan(target, target, fn)
    except AudioError:
        raise
    except Exception as exc:
        # MonitorPlanError and any resolver error become AudioError so
        # callers only need to handle one exception type.
        raise AudioError(str(exc)) from exc
    plan_target = getattr(plan, 'target', None)
    if plan_target != target:
        raise AudioError(
            f'采集目标解析不一致: 期望 {target!r}，实际 {plan_target!r}')
    return plan


def _pure_pipewire_plan(audio, target, layout):
    """Return a MonitorPlan for a pure PipeWire sink target."""
    AudioError = audio.AudioError
    raw_channels = getattr(layout, 'channels', None)
    channels = None
    if raw_channels is not None and not isinstance(raw_channels, bool):
        try:
            channels = int(raw_channels)
        except (TypeError, ValueError):
            channels = None
    detected = channels if channels is not None else 0
    if channels is None:
        raise AudioError(
            f'无法以 4 声道采集系统监听 {target}'
            f'（检测到 {detected} 声道，拒绝 2 声道下混）')
    if audio._looks_like_dualsense(target):
        if channels < 4:
            raise AudioError(
                f'无法以 4 声道采集系统监听 {target}'
                f'（检测到 {channels} 声道，拒绝 2 声道下混）')
        return audio.MonitorPlan(
            target, 4, PURE_PW_4CH_CHANNEL_MAP, True)
    channel_map = None
    if channels == 2:
        raw_map = getattr(layout, 'channel_map', None)
        if isinstance(raw_map, str) and raw_map.strip():
            channel_map = raw_map.strip()
        elif isinstance(raw_map, (list, tuple)):
            parts = [str(part).strip() for part in raw_map
                     if str(part).strip()]
            if parts:
                channel_map = ','.join(parts)
    return audio.MonitorPlan(target, 2, channel_map, False)


def monitor_plan_for_mode(mode, target=None, sink_channels_fn=None):
    """Channel plan helper shared by Engine open/refresh for non-legacy modes."""
    audio = _audio()
    mode_text = str(mode or '').strip().lower()
    if mode_text == 'pulse':
        return resolve_capture_monitor_plan(
            target, sink_channels_fn=sink_channels_fn)
    if mode_text == 'pipewire':
        target = str(target or '').strip()
        if not target:
            raise audio.AudioError(
                'monitor_target_unresolved: 无法确定默认输出 sink')
        layout = audio.pw_sink_layout(target)
        return _pure_pipewire_plan(audio, target, layout)
    raise ValueError(f'invalid capture mode: {mode!r}')


def capture_default_sink(mode, tuning=None, *, engine_sink=None,
                         routing_default='', pw_default=''):
    """Shared open/refresh target expression for non-legacy capture modes."""
    return resolve_monitor_target(
        mode, tuning, engine_sink=engine_sink,
        routing_default=routing_default, pw_default=pw_default)


def _capture_timing(audio, tuning):
    if tuning is None:
        return audio.AUDIO_LATENCY_MS, audio.AUDIO_PROCESS_TIME_MS
    latency = getattr(
        tuning, 'capture_latency_ms', audio.AUDIO_LATENCY_MS)
    process = getattr(
        tuning, 'capture_process_time_ms', audio.AUDIO_PROCESS_TIME_MS)
    return latency, process


def _start_and_cleanup(tap):
    try:
        tap.start()
    except Exception:
        try:
            tap.close()
        except Exception:
            pass
        raise


def open_pure_pipewire_monitor(probe, sink=None, tuning=None):
    """Open a pure PipeWire monitor tap (``pw-cat`` with capture.sink=true).

    Returns the started ``MonitorTap`` with ``capture_mode='pipewire'`` and
    ``target=<resolved node name>`` set only after ``start()`` succeeds.
    """
    audio = _audio()
    AudioError = audio.AudioError
    target = resolve_monitor_target(
        'pipewire', tuning, engine_sink=sink,
        pw_default=audio.pw_default_sink())
    if not target:
        raise AudioError('monitor_target_unresolved: 无法确定默认输出 sink')
    layout = audio.pw_sink_layout(target)
    plan = _pure_pipewire_plan(audio, target, layout)
    latency, process = _capture_timing(audio, tuning)
    tap = audio.MonitorTap(
        source=target, channels=plan.channels, backend='pwcat',
        fallback=False, channel_map=plan.channel_map, pure_pipewire=True,
        latency_ms=latency, process_time_ms=process)
    _start_and_cleanup(tap)
    tap.capture_mode = 'pipewire'
    tap.target = target
    return tap


def open_pulse_monitor_policy(probe, sink=None, tuning=None, *,
                              default_sink='', sink_channels_fn=None):
    """Open a Pulse-compatible monitor tap for policy ``pulse``.

    Never passes a raw sink to the legacy ``PulseBackend.open_monitor`` then
    relabels it: the resolved target (which may differ from ``default_sink``)
    is normalized by ``resolve_monitor_target`` and used for both the plan
    and the ``.monitor`` source.
    """
    audio = _audio()
    AudioError = audio.AudioError
    target = resolve_monitor_target(
        'pulse', tuning, engine_sink=sink, routing_default=default_sink)
    if not target:
        raise AudioError('无法确定默认输出 sink（系统音频监听不可用）')
    plan = resolve_capture_monitor_plan(
        target,
        sink_channels_fn=sink_channels_fn or audio.pulse_sink_channels)
    plan_target = getattr(plan, 'target', None)
    if plan_target != target:
        raise AudioError(
            f'采集目标解析不一致: 期望 {target!r}，实际 {plan_target!r}')
    kwargs = dict(
        source=plan_target + '.monitor', channels=plan.channels,
        backend='parec', fallback=False,
        channel_map=plan.channel_map)
    latency, process = _capture_timing(audio, tuning)
    if (latency != audio.AUDIO_LATENCY_MS
            or process != audio.AUDIO_PROCESS_TIME_MS):
        kwargs['latency_ms'] = latency
        kwargs['process_time_ms'] = process
    tap = audio.MonitorTap(**kwargs)
    _start_and_cleanup(tap)
    tap.capture_mode = 'pulse'
    tap.target = target
    return tap


__all__ = [
    'CAPTURE_POLICIES',
    'PURE_PW_4CH_CHANNEL_MAP',
    'resolve_monitor_target',
    'resolve_capture_monitor_plan',
    'monitor_plan_for_mode',
    'capture_default_sink',
    'open_pure_pipewire_monitor',
    'open_pulse_monitor_policy',
]
