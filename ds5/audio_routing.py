"""Default-output ownership and virtual-mic restore routing (standard library only).

This module is the single owner of default-sink arbitration state shared by
Engine and MicBridge.  It performs no subprocess/IO itself: callers supply an
explicit sink-command adapter and all IO happens outside the short state lock.
"""
from __future__ import annotations

import threading
import time
from collections import namedtuple
from dataclasses import dataclass

DEFAULT_SINK_RESTORE_WINDOW = 3.0
VIRTUAL_RETRY_INTERVAL = 1.0

WARNING_DUALSENSE = '系统立体声会上混到后声道并与触觉叠加'
WARNING_VIRTUAL_MIC = '默认输出是虚拟麦克风，系统声音会无声'
# Descriptive aliases used by callers/tests.
DUALSENSE_WARNING = WARNING_DUALSENSE
VIRTUAL_MIC_WARNING = WARNING_VIRTUAL_MIC

ERROR_NO_VIRTUAL_TARGET = '无法恢复默认输出：没有可用的输出设备'

DEFAULT_4CH_CHANNEL_MAP = 'front-left,front-right,rear-left,rear-right'

MonitorPlan = namedtuple(
    'MonitorPlan', 'target channels channel_map is_dualsense')


class MonitorPlanError(ValueError):
    """Pure monitor-plan rejection; audio.py wraps it as AudioError."""


# ---------------------------------------------------------------------------
# Pure sink helpers
# ---------------------------------------------------------------------------

def is_virtual_mic_sink(name, *, active_names=(), virtual_names=()):
    """Return True for the runtime virtual microphone sink or an active claim."""
    text = str(name or '')
    if not text:
        return False
    if text.startswith('ds5-mic-dn'):
        return True
    for extra in active_names or ():
        if extra and text == str(extra):
            return True
    for extra in virtual_names or ():
        if extra and text == str(extra):
            return True
    return False


def looks_like_dualsense(text):
    """Text-only DualSense sink heuristic (shared with monitor planning)."""
    low = str(text or '').lower()
    if 'dualsense' in low:
        return True
    # Also catch generic Controller cards that carry the Sony USB id.
    if '054c' in low and ('0ce6' in low or '0df2' in low):
        return True
    return False


def is_dualsense_sink(name, output_sink=None, *, active_names=(),
                      virtual_names=()):
    """Whether *name* is the DualSense sink (virtual names take precedence)."""
    text = str(name or '')
    if not text:
        return False
    if is_virtual_mic_sink(text, active_names=active_names,
                           virtual_names=virtual_names):
        return False
    out = str(output_sink or '')
    if out and text == out:
        return True
    return looks_like_dualsense(text)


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


def _normalize_sink_names(names):
    out = []
    for name in names or ():
        text = str(name or '').strip()
        if text and text not in out:
            out.append(text)
    return out


def select_switch_default_sink(available, prior='', allow_dualsense=False, *,
                               output_sink=None, active_names=(),
                               virtual_names=()):
    """Choose the sink a user switch/restore should target.

    Order: prior normal sink, first pci/builtin normal sink, first normal
    sink, then (only when allowed) prior/available DualSense sinks or the
    controller output sink.
    """
    names = _normalize_sink_names(available)
    primary = []
    fallback = []
    for name in names:
        if not name or is_virtual_mic_sink(
                name, active_names=active_names,
                virtual_names=virtual_names):
            continue
        if is_dualsense_sink(name, output_sink, active_names=active_names,
                             virtual_names=virtual_names):
            if allow_dualsense:
                fallback.append(name)
        else:
            primary.append(name)
    prior = str(prior or '')
    if prior and not is_virtual_mic_sink(
            prior, active_names=active_names, virtual_names=virtual_names):
        if prior in primary:
            return prior
        if allow_dualsense and prior in fallback:
            return prior
    for name in primary:
        low = name.lower()
        if 'pci' in low or 'builtin' in low:
            return name
    if primary:
        return primary[0]
    if allow_dualsense:
        if fallback:
            return fallback[0]
        sink = str(output_sink or '')
        if sink and not is_virtual_mic_sink(
                sink, active_names=active_names, virtual_names=virtual_names):
            return sink
    return None


def choose_virtual_target(previous, virtual_name, sinks):
    """Exact MicBridge target selection for restoring away from a virtual sink."""
    prev = str(previous or '').strip()
    name = str(virtual_name or '')
    sinks = list(sinks or ())
    if (prev and prev != name and not is_virtual_mic_sink(prev)
            and (not sinks or prev in sinks)):
        return prev
    return select_restore_default_sink('', name, sinks)


def resolve_monitor_plan(sink=None, default_sink=None, sink_channels=None):
    """Pure monitor target/channel resolution (audio.py adds AudioError)."""
    default = str(default_sink or '').strip()
    if not default:
        raise MonitorPlanError('无法确定默认输出 sink（系统音频监听不可用）')
    sink = str(sink or '').strip()
    target = sink if (sink and default == sink) else default
    try:
        is_dualsense = bool(looks_like_dualsense(target))
    except Exception:
        is_dualsense = False
    if not is_dualsense:
        return MonitorPlan(target, 2, None, False)
    try:
        detected = int(sink_channels(target)) if callable(sink_channels) else 0
    except Exception:
        detected = 0
    if detected < 4:
        raise MonitorPlanError(
            f'无法以 4 声道采集系统监听 {target}'
            f'（检测到 {detected} 声道，拒绝 2 声道下混）')
    return MonitorPlan(target, 4, DEFAULT_4CH_CHANNEL_MAP, True)


# ---------------------------------------------------------------------------
# Explicit sink-command adapters
# ---------------------------------------------------------------------------

class BackendSinkCommands:
    """Sink commands backed by an AudioBackend-like object.

    Missing/non-callable methods degrade to empty/False; callable failures
    propagate unchanged so the routing layer can apply its error policy.
    """

    def __init__(self, backend):
        self.backend = backend

    def default_sink(self):
        fn = getattr(self.backend, 'default_sink', None)
        if not callable(fn):
            return ''
        return fn() or ''

    def list_sinks(self):
        fn = getattr(self.backend, 'list_sinks', None)
        if not callable(fn):
            return []
        return list(fn() or [])

    def set_default_sink(self, name):
        fn = getattr(self.backend, 'set_default_sink', None)
        if not callable(fn):
            return False
        return bool(fn(name))


class AudioModuleSinkCommands:
    """Sink commands resolved dynamically from ds5.audio."""

    def default_sink(self):
        from . import audio as audio_mod
        fn = getattr(audio_mod, 'pactl_default_sink', None)
        if not callable(fn):
            return ''
        return fn() or ''

    def list_sinks(self):
        from . import audio as audio_mod
        fn = getattr(audio_mod, 'list_pulse_sinks', None)
        if not callable(fn):
            return []
        return list(fn() or [])

    def set_default_sink(self, name):
        from . import audio as audio_mod
        fn = getattr(audio_mod, 'set_pulse_default_sink', None)
        if not callable(fn):
            return False
        return bool(fn(name))


class MicModuleSinkCommands:
    """Sink commands resolved dynamically from ds5.mic (test patch seam)."""

    def default_sink(self):
        from . import mic as mic_mod
        fn = getattr(mic_mod, 'pactl_default_sink', None)
        if not callable(fn):
            return ''
        return fn() or ''

    def list_sinks(self):
        from . import mic as mic_mod
        fn = getattr(mic_mod, 'list_pulse_sinks', None)
        if not callable(fn):
            return []
        return list(fn() or [])

    def set_default_sink(self, name):
        from . import mic as mic_mod
        fn = getattr(mic_mod, 'set_pulse_default_sink', None)
        if not callable(fn):
            return False
        return bool(fn(name))


# ---------------------------------------------------------------------------
# Read-only snapshots and outcomes
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RoutingSnapshot:
    default_sink: str = ''
    is_dualsense: bool = False
    warning: str | None = None
    restored: bool = False
    can_switch: bool = False
    switch_target: str | None = None
    fresh: bool = False
    baseline: str = ''
    manual_dualsense: bool = False
    restore_pending: bool = False
    restore_deadline: float = 0.0
    restore_prior: str = ''
    virtual_error: str | None = None
    virtual_target: str = ''
    active_claim_names: tuple = ()

    def status_fields(self):
        return {
            'default_sink': self.default_sink,
            'default_sink_is_dualsense': self.is_dualsense,
            'default_sink_warning': self.warning,
            'default_sink_restored': self.restored,
            'can_switch_default_sink': self.can_switch,
        }


@dataclass(frozen=True)
class SwitchOutcome:
    target: str | None
    snapshot: RoutingSnapshot
    committed: bool


class _Claim:
    __slots__ = ('name', 'previous', 'target', 'error', 'retry_at',
                 'token', 'active')

    def __init__(self, name, previous, token):
        self.name = name
        self.previous = previous
        self.target = ''
        self.error = None
        self.retry_at = 0.0
        self.token = token
        self.active = True


_KEEP = object()
_UNSET = object()


# ---------------------------------------------------------------------------
# Routing state owner
# ---------------------------------------------------------------------------

class AudioRouting:
    """Single owner of default-sink arbitration and restore state."""

    def __init__(self, clock=time.monotonic,
                 restore_window=DEFAULT_SINK_RESTORE_WINDOW,
                 virtual_retry_interval=VIRTUAL_RETRY_INTERVAL):
        self.clock = clock if clock is not None else time.monotonic
        self.restore_window = float(restore_window)
        self.virtual_retry_interval = float(virtual_retry_interval)
        self._op_lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._state_epoch = 0

        self._default_sink = ''
        self._is_dualsense = False
        self._warning = None
        self._restored = False
        self._can_switch = False
        self._switch_target = None

        self._baseline = ''
        self._manual_dualsense = False
        self._restore_pending = False
        self._restore_deadline = 0.0
        self._restore_prior = ''
        self._armed_key = None

        self._claims = {}
        self._next_token = 0
        self._last_virtual_name = None
        self._output_sink = ''

    # -- locks -------------------------------------------------------------
    def _acquire_op(self, wait):
        if wait:
            self._op_lock.acquire()
            return True
        return self._op_lock.acquire(blocking=False)

    def _release_op(self):
        self._op_lock.release()

    # -- state helpers (call with _state_lock held) ------------------------
    def _active_names_locked(self):
        return tuple(name for name, claim in self._claims.items()
                     if claim.active)

    def _virtual_fields_locked(self):
        claim = None
        if (self._last_virtual_name is not None
                and self._last_virtual_name in self._claims):
            claim = self._claims[self._last_virtual_name]
        elif len(self._claims) == 1:
            claim = next(iter(self._claims.values()))
        if claim is None:
            return None, ''
        return claim.error, claim.target

    def _snapshot_locked(self, *, fresh=False):
        virtual_error, virtual_target = self._virtual_fields_locked()
        return RoutingSnapshot(
            default_sink=self._default_sink,
            is_dualsense=bool(self._is_dualsense),
            warning=self._warning,
            restored=bool(self._restored),
            can_switch=bool(self._can_switch),
            switch_target=self._switch_target,
            fresh=bool(fresh),
            baseline=self._baseline,
            manual_dualsense=bool(self._manual_dualsense),
            restore_pending=bool(self._restore_pending),
            restore_deadline=float(self._restore_deadline),
            restore_prior=self._restore_prior,
            virtual_error=virtual_error,
            virtual_target=virtual_target,
            active_claim_names=tuple(self._active_names_locked()),
        )

    def _publish_locked(self, *, default_sink, is_dualsense, warning,
                        restored, can_switch, switch_target):
        self._default_sink = default_sink
        self._is_dualsense = bool(is_dualsense)
        self._warning = warning
        self._restored = bool(restored)
        self._can_switch = bool(can_switch)
        self._switch_target = switch_target

    def _publish_empty_locked(self):
        self._publish_locked(
            default_sink='', is_dualsense=False, warning=None,
            restored=False, can_switch=False, switch_target=None)

    def _clear_pending_locked(self):
        self._restore_pending = False
        self._restore_deadline = 0.0
        self._restore_prior = ''

    def _apply_output_sink_locked(self, output_sink):
        """Update and return the controller output sink (state lock held).

        ``_UNSET`` means the argument was omitted and the stored value is
        reused; any explicit value (including ``None``/``''``) replaces it.
        """
        if output_sink is not _UNSET:
            self._output_sink = ('' if output_sink is None
                                 else (str(output_sink) or ''))
        return self._output_sink

    # -- claim IO helpers --------------------------------------------------
    def _failure_outcome(self, error, new_target, current, switch_target):
        return {
            'kind': 'failure',
            'error': error,
            'new_target': new_target,
            'publish': {
                'default_sink': current,
                'is_dualsense': False,
                'warning': WARNING_VIRTUAL_MIC,
                'restored': False,
                'can_switch': bool(switch_target),
                'switch_target': switch_target,
            },
            'baseline': _KEEP,
            'manual': _KEEP,
        }

    def _claim_restore_io(self, commands, *, claim_name, previous, sticky,
                          current, output_sink, virtual_names, active_names,
                          baseline):
        try:
            raw_sinks = commands.list_sinks() or []
            sinks = list(raw_sinks)
        except Exception:
            # List failures degrade to an empty candidate list; a usable
            # previous/sticky sink is still attempted (legacy behaviour).
            sinks = []
        try:
            base_prev = sticky or previous
            candidate = choose_virtual_target(base_prev, claim_name, sinks)
            if candidate and is_virtual_mic_sink(
                    candidate, active_names=active_names,
                    virtual_names=virtual_names):
                # Never restore to another active/known virtual microphone.
                candidate = ''
                for sink in sinks:
                    text = str(sink or '').strip()
                    if (not text or text == claim_name
                            or is_virtual_mic_sink(
                                text, active_names=active_names,
                                virtual_names=virtual_names)):
                        continue
                    candidate = text
                    break
            target = candidate or sticky
            if not target:
                switch_target = select_switch_default_sink(
                    sinks, prior=baseline, allow_dualsense=True,
                    output_sink=output_sink, active_names=active_names,
                    virtual_names=virtual_names)
                return self._failure_outcome(
                    ERROR_NO_VIRTUAL_TARGET, sticky, current, switch_target)
            new_target = target
            set_exc = None
            try:
                ok = bool(commands.set_default_sink(target))
            except Exception as exc:
                ok = False
                set_exc = exc
            if ok:
                is_ds = is_dualsense_sink(
                    new_target, output_sink, active_names=active_names,
                    virtual_names=virtual_names)
                if is_ds:
                    switch_target = select_switch_default_sink(
                        sinks, prior=baseline, allow_dualsense=False,
                        output_sink=output_sink, active_names=active_names,
                        virtual_names=virtual_names)
                    return {
                        'kind': 'success',
                        'error': None,
                        'new_target': new_target,
                        'publish': {
                            'default_sink': new_target,
                            'is_dualsense': True,
                            'warning': WARNING_DUALSENSE,
                            'restored': False,
                            'can_switch': bool(switch_target),
                            'switch_target': switch_target,
                        },
                        'baseline': _KEEP,
                        'manual': True,
                    }
                return {
                    'kind': 'success',
                    'error': None,
                    'new_target': new_target,
                    'publish': {
                        'default_sink': new_target,
                        'is_dualsense': False,
                        'warning': None,
                        'restored': True,
                        'can_switch': False,
                        'switch_target': None,
                    },
                    'baseline': new_target,
                    'manual': False,
                }
            if set_exc is not None:
                error = f'恢复默认输出失败: {target}: {set_exc}'
            else:
                error = f'恢复默认输出失败: {target}'
            switch_target = select_switch_default_sink(
                sinks, prior=baseline, allow_dualsense=True,
                output_sink=output_sink, active_names=active_names,
                virtual_names=virtual_names)
            return self._failure_outcome(
                error, new_target, current, switch_target)
        except Exception as exc:
            error = f'恢复默认输出失败: {exc}'
            switch_target = None
            try:
                switch_target = select_switch_default_sink(
                    [], prior=baseline, allow_dualsense=True,
                    output_sink=output_sink, active_names=active_names,
                    virtual_names=virtual_names)
            except Exception:
                pass
            return self._failure_outcome(
                error, sticky, current, switch_target)

    # -- baseline / output activation --------------------------------------
    def capture_baseline(self, commands, *, virtual_names=(), wait=True,
                         output_sink=_UNSET):
        if not self._acquire_op(wait):
            return self.snapshot()
        try:
            try:
                default = commands.default_sink() or ''
                if not isinstance(default, str):
                    default = str(default)
            except Exception:
                default = ''
            with self._state_lock:
                output_sink_eff = self._apply_output_sink_locked(output_sink)
                if default:
                    self._default_sink = default
                    active_names = self._active_names_locked()
                    if (not is_virtual_mic_sink(
                            default, active_names=active_names,
                            virtual_names=virtual_names)
                            and not is_dualsense_sink(
                                default, output_sink_eff,
                                active_names=active_names,
                                virtual_names=virtual_names)):
                        self._baseline = default
                return self._snapshot_locked(fresh=True)
        finally:
            self._release_op()

    def activate_output(self, device_key, output_sink=_UNSET):
        with self._op_lock:
            with self._state_lock:
                output_sink_eff = self._apply_output_sink_locked(output_sink)
                if self._armed_key == device_key:
                    return self._snapshot_locked(fresh=False)
                self._armed_key = device_key
                if self._manual_dualsense:
                    self._restore_prior = ''
                    self._restore_pending = False
                    self._restore_deadline = 0.0
                    return self._snapshot_locked(fresh=False)
                prior = self._baseline
                active_names = self._active_names_locked()
                if (not prior
                        or is_virtual_mic_sink(
                            prior, active_names=active_names)
                        or is_dualsense_sink(
                            prior, output_sink_eff,
                            active_names=active_names)):
                    prior = ''
                self._restore_prior = prior
                self._restore_pending = True
                self._restore_deadline = self.clock() + self.restore_window
                return self._snapshot_locked(fresh=False)

    def deactivate_output(self):
        with self._state_lock:
            self._state_epoch += 1
            self._publish_empty_locked()
            self._clear_pending_locked()
            self._armed_key = None
            self._output_sink = ''
            return self._snapshot_locked(fresh=False)

    def reset_status_fields(self):
        with self._state_lock:
            self._state_epoch += 1
            self._publish_empty_locked()
            return self._snapshot_locked(fresh=False)

    # -- observation -------------------------------------------------------
    def observe(self, commands, *, output_sink=_UNSET, virtual_names=(),
                wait=False):
        if not self._acquire_op(wait):
            return self.snapshot()
        try:
            virtual_names_eff = tuple(virtual_names or ())
            with self._state_lock:
                epoch = self._state_epoch
                output_sink_eff = self._apply_output_sink_locked(output_sink)
                snap_tokens = {
                    name: claim.token
                    for name, claim in self._claims.items()
                    if claim.active
                }
            try:
                current = commands.default_sink() or ''
                if not isinstance(current, str):
                    current = str(current)
            except Exception:
                current = ''
            # Time-based decisions must use the post-IO clock: an output
            # switch may have happened while default_sink() was running.
            now = self.clock()
            with self._state_lock:
                if self._state_epoch != epoch:
                    return self._snapshot_locked(fresh=False)
                pending_expired = (self._restore_pending
                                   and now > self._restore_deadline)
                if not current:
                    if pending_expired:
                        self._clear_pending_locked()
                    self._publish_empty_locked()
                    return self._snapshot_locked(fresh=True)
                active_names = self._active_names_locked()
                if is_virtual_mic_sink(
                        current, active_names=active_names,
                        virtual_names=virtual_names_eff):
                    if current in snap_tokens:
                        claim = self._claims.get(current)
                        if (claim is None or not claim.active
                                or claim.token != snap_tokens[current]):
                            return self._snapshot_locked(fresh=False)
                        claim_token = snap_tokens[current]
                    else:
                        claim = self._claims.get(current)
                        if claim is not None and claim.active:
                            claim_token = claim.token
                        else:
                            claim = None
                            claim_token = None
                    if claim is not None and claim.active:
                        plan = (
                            'claim', claim_token, claim.name, claim.previous,
                            claim.target, self._baseline, active_names)
                    else:
                        baseline = self._baseline
                        prior = baseline
                        if (not prior or prior == current
                                or is_virtual_mic_sink(
                                    prior, active_names=active_names,
                                    virtual_names=virtual_names_eff)
                                or is_dualsense_sink(
                                    prior, output_sink_eff,
                                    active_names=active_names,
                                    virtual_names=virtual_names_eff)):
                            prior = ''
                        plan = ('virtual', prior, active_names, baseline)
                else:
                    is_ds = is_dualsense_sink(
                        current, output_sink_eff, active_names=active_names,
                        virtual_names=virtual_names_eff)
                    if not is_ds:
                        if self._restore_pending and (
                                pending_expired or not self._restore_prior
                                or current != self._restore_prior):
                            self._clear_pending_locked()
                        self._baseline = current
                        self._manual_dualsense = False
                        for claim in self._claims.values():
                            if claim.active:
                                claim.previous = current
                                claim.target = current
                        self._publish_locked(
                            default_sink=current, is_dualsense=False,
                            warning=None, restored=False, can_switch=False,
                            switch_target=None)
                        return self._snapshot_locked(fresh=True)
                    pending = self._restore_pending and not pending_expired
                    prior = ''
                    if pending:
                        prior = self._restore_prior or self._baseline
                        if (not prior or prior == current
                                or is_virtual_mic_sink(
                                    prior, active_names=active_names,
                                    virtual_names=virtual_names_eff)):
                            prior = ''
                    plan = ('ds', prior, pending, self._baseline,
                            active_names)

            if plan[0] == 'claim':
                (_, claim_token, claim_name, claim_prev, claim_target,
                 baseline, active_names) = plan
                outcome = self._claim_restore_io(
                    commands, claim_name=claim_name, previous=claim_prev,
                    sticky=claim_target, current=current,
                    output_sink=output_sink_eff,
                    virtual_names=virtual_names_eff,
                    active_names=active_names, baseline=baseline)
                with self._state_lock:
                    if self._state_epoch != epoch:
                        return self._snapshot_locked(fresh=False)
                    claim = self._claims.get(claim_name)
                    if (claim is None or not claim.active
                            or claim.token != claim_token):
                        return self._snapshot_locked(fresh=False)
                    if pending_expired:
                        self._clear_pending_locked()
                    claim.error = outcome['error']
                    claim.target = outcome['new_target']
                    if outcome['kind'] == 'success':
                        post_now = self.clock()
                        claim.retry_at = post_now + self.virtual_retry_interval
                    self._last_virtual_name = claim_name
                    if outcome['publish'] is not None:
                        self._publish_locked(**outcome['publish'])
                    if outcome['baseline'] is not _KEEP:
                        self._baseline = outcome['baseline']
                    if outcome['manual'] is not _KEEP:
                        self._manual_dualsense = bool(outcome['manual'])
                    return self._snapshot_locked(fresh=True)

            if plan[0] == 'virtual':
                _, prior, active_names, baseline = plan
                available = None
                if prior:
                    try:
                        available = _normalize_sink_names(
                            commands.list_sinks() or [])
                    except Exception:
                        available = []
                    if available and prior not in available:
                        prior = ''
                ok = False
                if prior:
                    try:
                        ok = bool(commands.set_default_sink(prior))
                    except Exception:
                        ok = False
                if ok:
                    with self._state_lock:
                        if self._state_epoch != epoch:
                            return self._snapshot_locked(fresh=False)
                        if pending_expired:
                            self._clear_pending_locked()
                        self._last_virtual_name = current
                        is_ds_target = is_dualsense_sink(
                            prior, output_sink_eff, active_names=active_names,
                            virtual_names=virtual_names_eff)
                        if not is_ds_target:
                            self._baseline = prior
                        self._publish_locked(
                            default_sink=prior, is_dualsense=is_ds_target,
                            warning=None, restored=True, can_switch=False,
                            switch_target=None)
                        return self._snapshot_locked(fresh=True)
                try:
                    pick_names = commands.list_sinks() or []
                except Exception:
                    pick_names = []
                switch_target = select_switch_default_sink(
                    pick_names, prior=baseline, allow_dualsense=True,
                    output_sink=output_sink_eff, active_names=active_names,
                    virtual_names=virtual_names_eff)
                with self._state_lock:
                    if self._state_epoch != epoch:
                        return self._snapshot_locked(fresh=False)
                    if pending_expired:
                        self._clear_pending_locked()
                    self._last_virtual_name = current
                    self._publish_locked(
                        default_sink=current, is_dualsense=False,
                        warning=WARNING_VIRTUAL_MIC, restored=False,
                        can_switch=bool(switch_target),
                        switch_target=switch_target)
                    return self._snapshot_locked(fresh=True)

            # DS guard branch.
            _, prior, pending, baseline, active_names = plan
            restored = False
            if pending and prior:
                try:
                    available = _normalize_sink_names(
                        commands.list_sinks() or [])
                except Exception:
                    available = []
                if not available or prior in available:
                    try:
                        restored = bool(commands.set_default_sink(prior))
                    except Exception:
                        restored = False
            if restored:
                with self._state_lock:
                    if self._state_epoch != epoch:
                        return self._snapshot_locked(fresh=False)
                    self._clear_pending_locked()
                    self._baseline = prior
                    self._manual_dualsense = False
                    self._publish_locked(
                        default_sink=prior, is_dualsense=False, warning=None,
                        restored=True, can_switch=False, switch_target=None)
                    return self._snapshot_locked(fresh=True)
            try:
                pick_names = commands.list_sinks() or []
            except Exception:
                pick_names = []
            switch_target = select_switch_default_sink(
                pick_names, prior=baseline, allow_dualsense=False,
                output_sink=output_sink_eff, active_names=active_names,
                virtual_names=virtual_names_eff)
            with self._state_lock:
                if self._state_epoch != epoch:
                    return self._snapshot_locked(fresh=False)
                self._clear_pending_locked()
                self._manual_dualsense = True
                self._publish_locked(
                    default_sink=current, is_dualsense=True,
                    warning=WARNING_DUALSENSE, restored=False,
                    can_switch=bool(switch_target),
                    switch_target=switch_target)
                return self._snapshot_locked(fresh=True)
        finally:
            self._release_op()

    # -- virtual claims ----------------------------------------------------
    def claim_virtual_sink(self, name, previous=None):
        name = str(name or '')
        if not name:
            return 0
        previous = str(previous or '')
        with self._state_lock:
            self._next_token += 1
            token = self._next_token
            self._claims[name] = _Claim(name, previous, token)
            return token

    def ensure_virtual_sink(self, commands, name, *, force=False, wait=False,
                            output_sink=_UNSET):
        name = str(name or '')
        if not name:
            return False
        if not self._acquire_op(wait):
            return False
        try:
            with self._state_lock:
                claim = self._claims.get(name)
                if claim is None or not claim.active:
                    return False
                epoch = self._state_epoch
                token = claim.token
                previous = claim.previous
                sticky = claim.target
                retry_at = claim.retry_at
                active_names = self._active_names_locked()
                known_names = tuple(self._claims.keys())
                baseline = self._baseline
                output_sink_eff = self._apply_output_sink_locked(output_sink)
            entry_now = None
            try:
                entry_now = self.clock()
                if not force and entry_now < retry_at:
                    return False
                try:
                    current = commands.default_sink() or ''
                    if not isinstance(current, str):
                        current = str(current)
                except Exception:
                    # Read failures are treated as "no current sink"; the
                    # mismatch path below leaves existing errors untouched.
                    current = ''
                if current == name:
                    outcome = self._claim_restore_io(
                        commands, claim_name=name, previous=previous,
                        sticky=sticky, current=current,
                        output_sink=output_sink_eff,
                        virtual_names=known_names,
                        active_names=active_names, baseline=baseline)
                else:
                    clears = bool(current) and not is_virtual_mic_sink(
                        current, active_names=active_names,
                        virtual_names=known_names)
                    outcome = {
                        'kind': 'mismatch',
                        'clear': clears,
                        'current': current,
                        'error': None,
                        'new_target': sticky,
                        'publish': None,
                        'baseline': _KEEP,
                        'manual': _KEEP,
                    }
            except Exception as exc:
                # Clock/other unexpected failure.
                outcome = {
                    'kind': 'outer_no_publish',
                    'error': f'恢复默认输出失败: {exc}',
                    'new_target': sticky,
                    'publish': None,
                    'baseline': _KEEP,
                    'manual': _KEEP,
                }
            with self._state_lock:
                if self._state_epoch != epoch:
                    return False
                claim = self._claims.get(name)
                if (claim is None or not claim.active
                        or claim.token != token):
                    return False
                try:
                    commit_now = self.clock()
                except Exception:
                    commit_now = entry_now
                if commit_now is not None:
                    claim.retry_at = commit_now + self.virtual_retry_interval
                self._last_virtual_name = name
                if outcome['kind'] == 'mismatch':
                    if outcome['clear']:
                        claim.previous = outcome['current']
                        claim.target = outcome['current']
                        claim.error = None
                    return False
                if outcome['kind'] == 'outer_no_publish':
                    claim.error = outcome['error']
                    return False
                claim.error = outcome['error']
                claim.target = outcome['new_target']
                if outcome['publish'] is not None:
                    self._publish_locked(**outcome['publish'])
                if outcome['baseline'] is not _KEEP:
                    self._baseline = outcome['baseline']
                if outcome['manual'] is not _KEEP:
                    self._manual_dualsense = bool(outcome['manual'])
                return outcome['kind'] == 'success'
        finally:
            self._release_op()

    def release_virtual_sink(self, name, token=None):
        name = str(name or '')
        if not name:
            return
        with self._state_lock:
            claim = self._claims.get(name)
            if claim is None or not claim.active:
                return
            if token is not None and claim.token != token:
                return
            claim.active = False
            self._last_virtual_name = name

    def _set_claim_error(self, name, message):
        """Compatibility seam used by MicBridge's private error helper."""
        name = str(name or '')
        with self._state_lock:
            claim = self._claims.get(name)
            if claim is not None:
                claim.error = str(message) if message else None

    # -- switching ---------------------------------------------------------
    def switch_default(self, commands, *, output_sink=_UNSET, virtual_names=()):
        virtual_names_eff = tuple(virtual_names or ())
        with self._op_lock:
            with self._state_lock:
                epoch = self._state_epoch
                baseline = self._baseline
                output_sink_eff = self._apply_output_sink_locked(output_sink)
                active_names = self._active_names_locked()
            try:
                current = commands.default_sink() or ''
                if not isinstance(current, str):
                    current = str(current)
            except Exception:
                current = ''
            try:
                raw_sinks = commands.list_sinks() or []
            except Exception:
                raw_sinks = []
            switch_target = select_switch_default_sink(
                raw_sinks, prior=baseline,
                allow_dualsense=is_virtual_mic_sink(
                    current, active_names=active_names,
                    virtual_names=virtual_names_eff),
                output_sink=output_sink_eff, active_names=active_names,
                virtual_names=virtual_names_eff)
            if not switch_target:
                return SwitchOutcome(None, self.snapshot(), False)
            try:
                ok = bool(commands.set_default_sink(switch_target))
            except Exception:
                ok = False
            if not ok:
                return SwitchOutcome(None, self.snapshot(), False)
            with self._state_lock:
                if self._state_epoch != epoch:
                    return SwitchOutcome(
                        switch_target, self._snapshot_locked(fresh=False),
                        False)
                self._clear_pending_locked()
                for claim in self._claims.values():
                    if claim.active:
                        claim.target = switch_target
                is_ds = is_dualsense_sink(
                    switch_target, output_sink_eff,
                    active_names=self._active_names_locked(),
                    virtual_names=virtual_names_eff)
                if is_ds:
                    self._manual_dualsense = True
                    self._baseline = ''
                    warning = WARNING_DUALSENSE
                else:
                    self._baseline = switch_target
                    self._manual_dualsense = False
                    warning = None
                self._publish_locked(
                    default_sink=switch_target, is_dualsense=is_ds,
                    warning=warning, restored=False, can_switch=False,
                    switch_target=None)
                return SwitchOutcome(
                    switch_target, self._snapshot_locked(fresh=False), True)

    def current_default(self, commands):
        try:
            value = commands.default_sink() or ''
            if not isinstance(value, str):
                value = str(value)
            return value
        except Exception:
            return ''

    # -- read-only accessors ----------------------------------------------
    def snapshot(self):
        with self._state_lock:
            return self._snapshot_locked(fresh=False)

    def _claim_for_lookup_locked(self, name):
        if name is not None:
            return self._claims.get(str(name))
        if len(self._claims) == 1:
            return next(iter(self._claims.values()))
        return None

    def mic_error(self, name=None):
        with self._state_lock:
            claim = self._claim_for_lookup_locked(name)
            return claim.error if claim is not None else None

    def virtual_target(self, name=None):
        with self._state_lock:
            claim = self._claim_for_lookup_locked(name)
            return claim.target if claim is not None else ''

    def active_claim_names(self):
        with self._state_lock:
            return tuple(self._active_names_locked())


__all__ = [
    'DEFAULT_SINK_RESTORE_WINDOW', 'VIRTUAL_RETRY_INTERVAL',
    'WARNING_DUALSENSE', 'WARNING_VIRTUAL_MIC',
    'DUALSENSE_WARNING', 'VIRTUAL_MIC_WARNING',
    'ERROR_NO_VIRTUAL_TARGET', 'DEFAULT_4CH_CHANNEL_MAP',
    'MonitorPlan', 'MonitorPlanError',
    'is_virtual_mic_sink', 'looks_like_dualsense', 'is_dualsense_sink',
    'select_restore_default_sink', 'select_switch_default_sink',
    'choose_virtual_target', 'resolve_monitor_plan',
    'BackendSinkCommands', 'AudioModuleSinkCommands',
    'MicModuleSinkCommands',
    'RoutingSnapshot', 'SwitchOutcome', 'AudioRouting',
]
