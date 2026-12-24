"""GTK4 / libadwaita control panel for the DualSense toolkit."""
import logging
import math
import os
import signal
import sys
import threading
import time

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from ds5 import __version__, appimage, diagnostics  # noqa: E402
from ds5.config import Config  # noqa: E402
from ds5.engine import Engine  # noqa: E402
from ds5.runtime_status import RuntimeStatus  # noqa: E402
from ui.tray import TrayIcon  # noqa: E402

SPEAKER_OUTPUTS = ('扬声器', '耳机')
MAX_DESC_CHARS = 40
PRIVILEGED_SHUTDOWN_JOIN_TIMEOUT = 2.0
PRIVILEGED_CANCEL_JOIN_TIMEOUT = 0.5
SHUTDOWN_WAIT_BUDGET = 2.0
log = logging.getLogger(__name__)


def _start_thread_safely(thread, label, on_error=None):
    """Start a daemon worker thread, unwinding state if start fails."""
    try:
        thread.start()
        return True
    except BaseException as exc:
        log.error('启动后台线程失败（%s）: %s', label, exc)
        if on_error is not None:
            try:
                on_error(exc)
            except Exception:
                log.exception('清理线程启动失败状态时出错（%s）', label)
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        return False


def _desc(text):
    """Hard limit: every control/group description is at most 40 chars."""
    if len(text) > MAX_DESC_CHARS:
        raise ValueError(
            f'description exceeds {MAX_DESC_CHARS} chars ({len(text)}): {text}')
    return text


def _clip_text(text, limit=MAX_DESC_CHARS):
    text = str(text or '')
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[:limit - 1] + '…'


def _bridge_warning_text(state):
    """Short bridge cleanup/driver warning shown in off/usb/error states."""
    if not state:
        return None
    driver_error = state.get('bridge_driver_error')
    cleanup_errors = state.get('bridge_cleanup_errors') or []
    error = state.get('bridge_error')
    if driver_error:
        prefix = '桥接驱动恢复失败: '
        detail = driver_error
    elif cleanup_errors:
        prefix = '桥接清理失败: '
        detail = cleanup_errors[-1]
    elif error:
        prefix = '桥接错误: '
        detail = error
    else:
        return None
    detail = str(detail).splitlines()[0] if str(detail) else ''
    room = MAX_DESC_CHARS - len(prefix)
    if room <= 1:
        return _clip_text(prefix, MAX_DESC_CHARS)
    return prefix + _clip_text(detail, room)


def _runtime_status_for(engine):
    getter = getattr(engine, 'runtime_status', None)
    if callable(getter):
        try:
            status = getter()
            if status is not None and callable(
                    getattr(status, 'overview', None)):
                return status
        except Exception:
            pass
    return RuntimeStatus.from_engine_like(engine)


_BRIDGE_WARNING_PREFIXES = {
    'driver': '桥接驱动恢复失败: ',
    'cleanup': '桥接清理失败: ',
    'error': '桥接错误: ',
}


def _bridge_overview_warning(state):
    kind = state.get('warning_kind')
    prefix = _BRIDGE_WARNING_PREFIXES.get(kind)
    if not prefix:
        return None
    detail = state.get('detail')
    detail = str(detail) if detail is not None else ''
    detail = detail.splitlines()[0] if detail else ''
    room = MAX_DESC_CHARS - len(prefix)
    if room <= 1:
        return _clip_text(prefix, MAX_DESC_CHARS)
    return prefix + _clip_text(detail, room)


def _bridge_extra_mic(mic):
    if not isinstance(mic, dict):
        return ''
    try:
        return (f" · mic {mic.get('packets', 0)} 包 / "
                f"{mic.get('enabled') and '开' or '关'}")
    except Exception:
        return ''


def _bridge_status_subtitle(state, bridge=None):
    if isinstance(state, dict) and 'state' in state:
        br = state.get('state')
        warning = _bridge_overview_warning(state)
        if br == 'running':
            return '运行中（虚拟 USB）' + _bridge_extra_mic(state.get('mic'))
        if br == 'usb':
            base = 'USB 直连，无需桥接'
            if warning:
                return _clip_text(f'{base} · {warning}', MAX_DESC_CHARS)
            return base
        if br == 'error':
            if warning:
                return warning
            detail = state.get('detail')
            return _clip_text('错误: ' + str(detail or ''), MAX_DESC_CHARS)
        if warning:
            return warning
        return '关闭'
    if not isinstance(state, dict):
        state = {}
    br = state.get('bridge')
    if br == 'running':
        mic = None
        if bridge is not None:
            getter = getattr(bridge, 'mic_summary', None)
            if callable(getter):
                try:
                    mic = getter()
                except Exception:
                    mic = None
        return '运行中（虚拟 USB）' + _bridge_extra_mic(mic)
    warning = _bridge_warning_text(state)
    if br == 'usb':
        base = 'USB 直连，无需桥接'
        if warning:
            return _clip_text(f'{base} · {warning}', MAX_DESC_CHARS)
        return base
    if br == 'error':
        if warning:
            return warning
        return _clip_text('错误: ' + str(state.get('bridge_error') or ''),
                          MAX_DESC_CHARS)
    if warning:
        return warning
    return '关闭'


def _diag_status_texts(summary=None, error=None):
    """Short subtitles for the three configuration status rows."""
    if error:
        lines = str(error).splitlines()
        detail = lines[0] if lines else str(error)
        text = _clip_text('检测失败: ' + detail, MAX_DESC_CHARS)
        return {'driver': text, 'dependencies': text, 'permission': text}
    if not summary:
        return {
            'driver': '检测中…',
            'dependencies': '检测中…',
            'permission': '检测中…',
        }
    driver = summary.get('driver') or {}
    if driver.get('ok'):
        driver_text = '正常：内核模块与加载配置就绪'
    else:
        missing = '、'.join(driver.get('missing') or []) or '未知'
        driver_text = _clip_text('缺少: ' + missing)

    deps = summary.get('dependencies') or {}
    if deps.get('ok'):
        deps_text = '正常：必需依赖完整'
    else:
        missing = deps.get('missing') or []
        deps_text = _clip_text(
            f'缺少 {len(missing)} 项: ' + '、'.join(str(m) for m in missing))

    perm = summary.get('permission') or {}
    if perm.get('ok'):
        unverified = perm.get('unverified') or []
        if unverified:
            perm_text = _clip_text(
                '已配置（' + '、'.join(unverified) + ' 未确认）')
        else:
            perm_text = '已配置'
    else:
        parts = []
        if perm.get('missing'):
            parts.append('缺少 ' + '、'.join(perm['missing']))
        if perm.get('outdated'):
            parts.append('过旧 ' + '、'.join(perm['outdated']))
        if perm.get('unverified'):
            parts.append('未确认 ' + '、'.join(perm['unverified']))
        perm_text = _clip_text(
            '未配置: ' + '；'.join(parts) if parts else '未配置')
    return {
        'driver': driver_text,
        'dependencies': deps_text,
        'permission': perm_text,
    }


def _diagnostics_warning_state(summary=None, error=None):
    """Return ``(severity, message)`` for the persistent warning badge.

    Severity is ``'error'`` (red) for missing/outdated permission or required
    components that are not configured, ``'warning'`` (yellow) for an
    unverified permission state or an unreadable diagnostics result, and
    ``None`` when everything required is configured.
    """
    if error:
        detail = str(error).splitlines()[0] if str(error) else ''
        detail = _clip_text(detail, 80)
        message = '系统配置检测失败: ' + (detail or '未知错误')
        return ('warning', message + '。点击打开配置页查看。')
    if not summary:
        return None
    permission = summary.get('permission') or {}
    if not permission.get('ok', True):
        missing = [str(item) for item in (permission.get('missing') or [])]
        outdated = [str(item) for item in (permission.get('outdated') or [])]
        unverified = [str(item) for item in (permission.get('unverified') or [])]
        if missing or outdated:
            parts = []
            if missing:
                parts.append('未配置: ' + '、'.join(missing))
            if outdated:
                parts.append('需要更新: ' + '、'.join(outdated))
            message = '系统权限' + '；'.join(parts)
            return ('error', message + '。点击打开配置页进行配置。')
        if unverified:
            message = '系统权限状态未确认: ' + '、'.join(unverified)
            return ('warning', message + '。点击打开配置页查看。')
        return ('error', '系统权限未配置。点击打开配置页进行配置。')
    driver = summary.get('driver') or {}
    if not driver.get('ok', True):
        missing = [str(item) for item in (driver.get('missing') or [])]
        suffix = '（缺少 ' + '、'.join(missing) + '）' if missing else ''
        return (
            'error',
            f'驱动配置不完整{suffix}。点击打开配置页查看。')
    dependencies = summary.get('dependencies') or {}
    if not dependencies.get('ok', True):
        missing = [str(item) for item in (dependencies.get('missing') or [])]
        suffix = '（' + '、'.join(missing) + '）' if missing else ''
        return (
            'error',
            f'运行依赖缺失{suffix}。点击打开配置页查看。')
    return None


def _format_number(value, decimals):
    if decimals <= 0:
        return str(int(round(float(value))))
    return f'{float(value):.{decimals}f}'


def _parse_number(text, decimals, unit=''):
    """Parse a user-typed number; a unit suffix must match the row's unit."""
    s = (text or '').strip()
    low = s.lower()
    if unit:
        accepted = [unit.lower()]
        if unit == 'dBFS':
            accepted.append('db')
        for suffix in accepted:
            if low.endswith(suffix):
                s = s[:-len(suffix)].strip()
                break
    if not s:
        return None
    try:
        value = float(s)
    except ValueError:
        return None
    if not math.isfinite(value):
        return None
    return round(value, decimals) if decimals > 0 else int(round(value))


def _escape_markup_text(text):
    text = '' if text is None else str(text)
    escape = getattr(GLib, 'markup_escape_text', None)
    if escape is not None:
        try:
            return escape(text)
        except Exception:
            pass
    return (text.replace('&', '&amp;').replace('<', '&lt;')
            .replace('>', '&gt;'))


def _set_row_subtitle(row, text):
    """Set a dynamic row subtitle without interpreting Pango markup."""
    text = '' if text is None else str(text)
    set_use_markup = getattr(row, 'set_use_markup', None)
    if set_use_markup is not None:
        try:
            set_use_markup(False)
        except Exception:
            pass
        row.set_subtitle(text)
        return
    row.set_subtitle(_escape_markup_text(text))


def _response_appearance(toolkit, name):
    enum = getattr(toolkit, 'ResponseAppearance', None)
    if enum is None or not name:
        return None
    return getattr(enum, name, None)


def _present_message_dialog(parent, heading, body, responses, *,
                            default_response=None, close_response=None,
                            on_response=None):
    """Present a message dialog on libadwaita 1.1 and newer.

    ``responses`` is an iterable of ``(response_id, label, appearance)``
    tuples.  libadwaita 1.1 (Ubuntu 22.04 baseline) has no
    ``Adw.MessageDialog``/``Adw.ResponseAppearance``; fall back to
    ``Gtk.MessageDialog`` there.  Returns the dialog or None.
    """
    dialog_cls = getattr(Adw, 'MessageDialog', None)
    if dialog_cls is not None:
        dialog = dialog_cls(
            transient_for=parent, heading=heading, body=body)
        for response_id, label, appearance in responses:
            dialog.add_response(response_id, label)
            value = _response_appearance(Adw, appearance)
            if value is not None:
                dialog.set_response_appearance(response_id, value)
        if default_response is not None:
            dialog.set_default_response(default_response)
        if close_response is not None:
            dialog.set_close_response(close_response)
        if on_response is not None:
            dialog.connect('response', on_response)
        dialog.present()
        return dialog

    message_dialog_cls = getattr(Gtk, 'MessageDialog', None)
    if message_dialog_cls is None:
        return None
    kwargs = {
        'transient_for': parent,
        'modal': True,
        'text': heading,
        'secondary_text': body,
    }
    buttons_none = getattr(getattr(Gtk, 'ButtonsType', None), 'NONE', None)
    if buttons_none is not None:
        kwargs['buttons'] = buttons_none
    try:
        dialog = message_dialog_cls(**kwargs)
    except TypeError:
        dialog = message_dialog_cls(
            transient_for=parent, modal=True, text=heading,
            secondary_text=body)
    id_to_response = {}
    response_to_id = {}
    for index, (response_id, label, appearance) in enumerate(responses, 1):
        id_to_response[index] = response_id
        response_to_id[response_id] = index
        button = dialog.add_button(label, index)
        css_class = None
        if appearance == 'DESTRUCTIVE':
            css_class = 'destructive-action'
        elif appearance == 'SUGGESTED':
            css_class = 'suggested-action'
        add_css_class = getattr(button, 'add_css_class', None)
        if css_class and callable(add_css_class):
            try:
                add_css_class(css_class)
            except Exception:
                pass
    default_id = response_to_id.get(default_response)
    if default_id is not None:
        setter = getattr(dialog, 'set_default_response', None)
        if setter is not None:
            setter(default_id)

    response_type = getattr(Gtk, 'ResponseType', None)
    close_event_ids = set()
    for name in ('DELETE_EVENT', 'CLOSE'):
        value = getattr(response_type, name, None)
        if value is not None:
            try:
                close_event_ids.add(int(value))
            except (TypeError, ValueError):
                pass

    def _gtk_response(dlg, numeric_id):
        try:
            key = int(numeric_id)
        except (TypeError, ValueError):
            key = numeric_id
        # Gtk.MessageDialog has no set_close_response API: map Escape/window
        # close (DELETE_EVENT/CLOSE) and any unknown non-button response to
        # the caller's close_response explicitly.
        response_id = id_to_response.get(key, close_response)
        if key in close_event_ids:
            response_id = close_response
        try:
            dlg.close()
        except Exception:
            pass
        if on_response is not None and response_id is not None:
            try:
                on_response(dlg, response_id)
            except Exception:
                log.debug('处理对话框响应失败', exc_info=True)

    dialog.connect('response', _gtk_response)
    dialog.present()
    return dialog


def _numeric_row(title, subtitle, config, key, lo, hi, step, decimals=0,
                 unit='', on_change=None, flush_callbacks=None):
    """ActionRow with slider, +/- buttons and an Enter-to-apply value entry.

    The entry is the authoritative display of the current value and unit;
    the slider keeps drag control, the buttons nudge by one step.
    Scale drags update memory/UI immediately and debounce the disk save and
    engine/HID apply; discrete edits apply immediately.
    """
    row = Adw.ActionRow(title=title, subtitle=_desc(subtitle))
    row.set_title_lines(0)
    row.set_subtitle_lines(0)

    def coerce(value):
        value = max(float(lo), min(float(hi), float(value)))
        if decimals <= 0:
            return int(round(value))
        return round(value, decimals)

    current = coerce(config.get(key))
    last_saved = current
    pending_timer = {'id': None}

    box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    box.set_valign(Gtk.Align.CENTER)

    step_text = _format_number(step, 0 if float(step).is_integer() else 2)
    minus = Gtk.Button(label='−')
    minus.set_valign(Gtk.Align.CENTER)
    minus.set_focus_on_click(False)
    minus.set_tooltip_text(f'减少 {step_text}{unit}')

    scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, lo, hi, step)
    scale.set_hexpand(True)
    scale.set_valign(Gtk.Align.CENTER)
    scale.set_size_request(200, -1)
    scale.set_digits(max(0, decimals))
    scale.set_draw_value(False)
    scale.set_value(current)

    plus = Gtk.Button(label='+')
    plus.set_valign(Gtk.Align.CENTER)
    plus.set_focus_on_click(False)
    plus.set_tooltip_text(f'增加 {step_text}{unit}')

    entry = Gtk.Entry()
    entry.set_width_chars(7)
    entry.set_max_width_chars(8)
    entry.set_alignment(1.0)
    entry.set_valign(Gtk.Align.CENTER)
    entry.set_text(_format_number(current, decimals))
    lo_text = _format_number(lo, decimals)
    hi_text = _format_number(hi, decimals)
    suffix = f' {unit}' if unit else ''
    entry.set_tooltip_text(
        f'输入数值后按 Enter 应用（范围 {lo_text}–{hi_text}{suffix}）')

    box.append(minus)
    box.append(scale)
    box.append(plus)
    box.append(entry)
    if unit:
        unit_label = Gtk.Label(label=unit)
        unit_label.add_css_class('dim-label')
        unit_label.set_valign(Gtk.Align.CENTER)
        box.append(unit_label)
    row.add_suffix(box)

    syncing = False

    def update_aux():
        entry.set_text(_format_number(current, decimals))
        minus.set_sensitive(current > lo)
        plus.set_sensitive(current < hi)

    def cancel_pending():
        timer_id = pending_timer['id']
        if timer_id is None:
            return False
        pending_timer['id'] = None
        remove = getattr(GLib, 'source_remove', None)
        if remove is not None:
            try:
                remove(timer_id)
            except Exception:
                pass
        return True

    def commit_pending():
        nonlocal last_saved
        pending_timer['id'] = None
        if current == last_saved:
            return False
        last_saved = current
        config.set(key, current, save=True)
        if on_change:
            on_change()
        return False

    def on_debounce_timeout():
        pending_timer['id'] = None
        commit_pending()
        return False

    def schedule_commit():
        if pending_timer['id'] is not None:
            return
        timeout_add = getattr(GLib, 'timeout_add', None)
        if timeout_add is None:
            commit_pending()
            return
        try:
            pending_timer['id'] = timeout_add(250, on_debounce_timeout)
        except Exception:
            pending_timer['id'] = None
            commit_pending()

    def flush_pending():
        if pending_timer['id'] is None:
            return
        cancel_pending()
        commit_pending()

    if flush_callbacks is not None:
        flush_callbacks.append(flush_pending)

    def apply(value, from_scale=False):
        nonlocal current, syncing, last_saved
        value = coerce(value)
        changed = value != current
        current = value
        if from_scale:
            update_aux()
        else:
            syncing = True
            scale.set_value(current)
            syncing = False
            update_aux()
        if not changed:
            return
        if from_scale:
            # During a drag only update memory; persist and apply once the
            # value settles or the window is closed.
            config.set(key, current, save=False)
            schedule_commit()
            return
        cancel_pending()
        if current == last_saved:
            config.set(key, current, save=False)
            return
        last_saved = current
        config.set(key, current, save=True)
        if on_change:
            on_change()

    def on_scale(_scale):
        if syncing:
            return
        apply(_scale.get_value(), from_scale=True)

    def on_activate(_entry):
        parsed = _parse_number(entry.get_text(), decimals, unit)
        if parsed is None:
            entry.set_text(_format_number(current, decimals))
            return
        apply(parsed)

    def on_focus_leave(*_args):
        # Enter applies; leaving the field without Enter restores the
        # last applied value so the entry never disagrees with config.
        entry.set_text(_format_number(current, decimals))

    minus.connect('clicked', lambda *_: apply(current - step))
    plus.connect('clicked', lambda *_: apply(current + step))
    scale.connect('value-changed', on_scale)
    entry.connect('activate', on_activate)
    focus = Gtk.EventControllerFocus()
    focus.connect('leave', on_focus_leave)
    entry.add_controller(focus)
    minus.set_sensitive(current > lo)
    plus.set_sensitive(current < hi)
    return row


def _switch_row(title, subtitle, config, key, on_change=None, registry=None):
    # Adw.SwitchRow is libadwaita 1.4+; keep the same layout on 1.1 using
    # ActionRow + Gtk.Switch so Ubuntu 22.04's libadwaita works.
    row = Adw.ActionRow(title=title, subtitle=_desc(subtitle))
    row.set_title_lines(0)
    row.set_subtitle_lines(0)
    switch = Gtk.Switch()
    switch.set_valign(Gtk.Align.CENTER)
    switch.set_active(bool(config.get(key)))
    row.add_suffix(switch)
    row.set_activatable_widget(switch)

    group = None
    if registry is not None:
        group = registry.setdefault(key, {'switches': [], 'syncing': False})
        group['switches'].append(switch)

    def handler(_switch, _state):
        if group is not None and group['syncing']:
            return
        active = bool(switch.get_active())
        if group is not None:
            group['syncing'] = True
            try:
                for other in group['switches']:
                    if other is not switch and bool(other.get_active()) != active:
                        other.set_active(active)
            finally:
                group['syncing'] = False
        config.set(key, active)
        if on_change:
            on_change()

    switch.connect('notify::active', handler)
    return row


def _combo_row(title, subtitle, config, key, choices, on_change=None):
    row = Adw.ComboRow(title=title, subtitle=_desc(subtitle),
                       model=Gtk.StringList.new(list(choices)))
    row.set_title_lines(0)
    row.set_subtitle_lines(0)
    try:
        idx = list(choices).index(config.get(key))
    except ValueError:
        idx = 0
    row.set_selected(idx)

    def handler(_r, _pspec):
        config.set(key, choices[row.get_selected()])
        if on_change:
            on_change()

    row.connect('notify::selected', handler)
    return row


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app, config: Config, engine: Engine, tray=None):
        super().__init__(application=app, title='DualSense')
        self.config = config
        self.engine = engine
        self.tray = tray
        self._diag_report = None
        self._diag_summary = None
        self._diag_error = None
        self._diag_loading = False
        self._diag_refresh_pending = False
        self._diag_dialog = None
        self._confirm_dialog = None
        self._diag_icons = {}
        self._privileged_busy = False
        self._switch_registry = {}
        self._flush_callbacks = []
        self._sink_switch_in_progress = False
        self._sink_switch_thread = None
        self.set_default_size(980, 780)
        self.connect('close-request', self._on_close_request)

        # Adw.ToolbarView is libadwaita 1.4+; a vertical box with a
        # HeaderBar works on 1.1 (Ubuntu 22.04) and later versions alike.
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle(title='DualSense', subtitle='Linux 控制面板'))
        content.append(header)
        self.set_content(content)

        stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher(stack=stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)
        self._stack = stack
        content.append(stack)

        warning_button = None
        try:
            warning_button = Gtk.Button.new_from_icon_name(
                'dialog-warning-symbolic')
        except Exception:
            try:
                warning_button = Gtk.Button(label='!')
            except Exception:
                warning_button = None
        if warning_button is not None:
            try:
                warning_button.set_valign(Gtk.Align.CENTER)
                warning_button.set_tooltip_text('系统配置需要处理，点击打开配置页')
                warning_button.add_css_class('flat')
                warning_button.set_visible(False)
                warning_button.connect(
                    'clicked', self._on_config_warning_clicked)
                header.pack_end(warning_button)
            except Exception:
                log.debug('创建配置警告按钮失败', exc_info=True)
                warning_button = None
        self._warning_button = warning_button

        self._haptic_page = None
        self._debug_page = None
        self._calibration_window = None
        try:
            self.connect('destroy', self._on_window_destroy)
        except Exception:
            pass
        for page, name, title, icon in (
                (self._page_overview(), 'overview', '总览', 'audio-speakers-symbolic'),
                (self._page_haptic(), 'haptic', '触觉', 'audio-headphones-symbolic'),
                (self._page_debug(), 'debug', '调试', 'utilities-system-monitor-symbolic'),
                (self._page_speaker(), 'speaker', '扬声器', 'audio-volume-high-symbolic'),
                (self._page_mic(), 'mic', '麦克风', 'audio-input-microphone-symbolic'),
                (self._page_config(), 'config', '配置', 'emblem-system-symbolic')):
            child = stack.add_titled(page, name, title)
            child.set_icon_name(icon)
        self._refresh_diagnostics()

    # ---------- helpers ----------
    def wait_for_background_ops(self, timeout=None):
        """Join non-privileged background work before engine teardown."""
        thread = getattr(self, '_sink_switch_thread', None)
        if thread is None or thread is threading.current_thread():
            return
        alive = getattr(thread, 'is_alive', None)
        try:
            if alive is None or alive():
                thread.join(timeout)
        except Exception:
            pass

    def flush_pending_values(self):
        for flush in getattr(self, '_flush_callbacks', ()):
            try:
                flush()
            except Exception:
                log.debug('保存待处理的数值设置失败', exc_info=True)

    def _on_close_request(self, *_args):
        self.flush_pending_values()
        app = self.get_application()
        if getattr(app, '_quitting', False):
            return False
        tray = self.tray
        tray_usable = tray is not None and (
            not getattr(tray, 'failed', False)
            and (getattr(tray, 'available', False)
                 or getattr(tray, 'pending', False)))
        if self.config.get('minimize_to_tray') and tray_usable:
            self.set_visible(False)
            return True
        if app is not None:
            active_fn = getattr(app, '_privileged_operation_active', None)
            if callable(active_fn):
                operation_active = active_fn()
            else:
                operation_active = bool(
                    getattr(app, '_setup_in_progress', False)
                    or getattr(app, '_uninstall_in_progress', False))
            if operation_active:
                show_dialog = getattr(
                    app, '_show_operation_in_progress_dialog', None)
                if callable(show_dialog):
                    show_dialog('请等待系统权限操作完成后再关闭窗口。')
                return True
        return False

    def _page(self):
        page = Adw.PreferencesPage()
        return page

    def _group(self, page, title, desc=None):
        group = Adw.PreferencesGroup(
            title=title, description=_desc(desc) if desc else None)
        page.add(group)
        return group

    def _apply(self):
        """Config changed: re-apply live engine settings."""
        eng = self.engine
        try:
            overview = _runtime_status_for(eng).overview()
        except Exception:
            overview = {}
        device = overview.get('device') if isinstance(overview, dict) else None
        if not isinstance(device, dict) or not device.get('connected'):
            return
        try:
            eng._apply_speaker()
        except Exception:
            pass

    def _fallback_page(self, title, reason):
        page = self._page()
        try:
            group = self._group(page, title, reason)
            group.add(Adw.ActionRow(
                title='页面加载失败',
                subtitle='请查看日志后重新启动应用。'))
        except Exception:
            pass
        return page

    def _page_haptic(self):
        try:
            from ui.haptic_page import build_haptic_page
            page, self._haptic_page = build_haptic_page(self)
            return page
        except Exception:
            log.exception('创建触觉页失败')
            self._haptic_page = None
            return self._fallback_page('触觉页不可用', '页面初始化失败，请查看日志。')

    def _page_debug(self):
        try:
            from ui.debug_page import build_debug_page
            page, self._debug_page = build_debug_page(self)
            return page
        except Exception:
            log.exception('创建调试页失败')
            self._debug_page = None
            return self._fallback_page('调试页不可用', '页面初始化失败，请查看日志。')

    def _on_window_destroy(self, *_args):
        cw = getattr(self, '_calibration_window', None)
        if cw is not None:
            try:
                cw._cleanup()
            except Exception:
                pass
            self._calibration_window = None
        dp = getattr(self, '_debug_page', None)
        if dp is not None:
            try:
                dp.stop_timer()
            except Exception:
                pass
        hp = getattr(self, '_haptic_page', None)
        if hp is not None:
            try:
                hp.pause_layer_refresh()
            except Exception:
                pass

    # ---------- pages ----------
    def _page_overview(self):
        page = self._page()
        g = self._group(page, '连接')
        self.lbl_summary = Adw.ActionRow(title='当前状态', subtitle='扫描中…')
        g.add(self.lbl_summary)
        self.lbl_dev = Adw.ActionRow(title='手柄', subtitle='扫描中…')
        g.add(self.lbl_dev)
        self.lbl_batt = Adw.ActionRow(title='电量', subtitle='-')
        g.add(self.lbl_batt)
        self.lbl_audio = Adw.ActionRow(title='音频链路', subtitle='-')
        g.add(self.lbl_audio)
        self.lbl_sink = Adw.ActionRow(title='默认输出', subtitle='-')
        self.btn_sink = Gtk.Button(label='切换输出')
        self.btn_sink.set_valign(Gtk.Align.CENTER)
        self.btn_sink.set_tooltip_text('切换到内置声卡或其他输出')
        self.btn_sink.connect('clicked', self._on_switch_default_sink)
        self.lbl_sink.add_suffix(self.btn_sink)
        g.add(self.lbl_sink)
        self.lbl_bridge = Adw.ActionRow(title='蓝牙桥接', subtitle='-')
        g.add(self.lbl_bridge)
        self.lbl_mic = Adw.ActionRow(title='麦克风', subtitle='-')
        g.add(self.lbl_mic)

        g2 = self._group(page, '开关')
        g2.add(_switch_row(
            '音频与事件触觉（握把）',
            '系统音频与事件触觉总开关；关闭不影响原生振动与音频触觉。',
            self.config, 'haptics_enabled', self._apply,
            registry=self._switch_registry))
        g2.add(_switch_row(
            '手柄扬声器 / 耳机输出',
            '控制手柄喇叭/耳机输出；关闭仅静音硬件，不影响握把触觉。',
            self.config, 'speaker_enabled', self._apply,
            registry=self._switch_registry))
        g2.add(_switch_row(
            '麦克风降噪',
            '开启高通+频谱降噪+噪声门；关闭直通，噪声门仍按阈值生效。',
            self.config, 'mic_denoise', self._apply,
            registry=self._switch_registry))
        g2.add(_switch_row(
            '蓝牙自动桥接',
            '蓝牙手柄自动虚拟成 USB 手柄（含虚拟声卡/麦克风）。',
            self.config, 'bridge_auto', registry=self._switch_registry))
        g2.add(_switch_row(
            '关闭时最小化到托盘',
            '关闭窗口时隐藏到托盘后台运行。',
            self.config, 'minimize_to_tray', registry=self._switch_registry))

        g_about = self._group(page, '版本与致谢')
        g_about.add(Adw.ActionRow(
            title='关于',
            subtitle=f'DS5Hub Linux {__version__}'))
        g_about.add(Adw.ActionRow(
            title='致谢',
            subtitle='借鉴并感谢 PS5Haptics、DS5-USBIP 项目'))

        GLib.timeout_add(300, self._update_status)
        return page

    def _update_status(self):
        overview = _runtime_status_for(self.engine).overview()
        dev = overview.get('device') or {}
        if dev.get('connected'):
            model = ('DualSense Edge'
                     if (dev.get('product') == 0x0DF2
                         or dev.get('is_edge')) else 'DualSense')
            kind_code = dev.get('kind')
            if kind_code == 'virtual_usb':
                kind = '蓝牙(虚拟USB)'
            elif kind_code == 'usb':
                kind = 'USB'
            elif kind_code == 'bt':
                kind = 'BT'
            elif kind_code:
                kind = str(kind_code).upper()
            else:
                kind = '-'
            device_text = f'{model} · {kind}'
            product = dev.get('product')
            product_text = (f'{product:04x}'
                            if isinstance(product, int) else '-')
            _set_row_subtitle(
                self.lbl_dev,
                f'{model} · {kind} · {dev.get("path")} · {product_text}')
        else:
            device_text = '未连接手柄'
            _set_row_subtitle(self.lbl_dev, '未连接')
        bat = dev.get('battery')
        _set_row_subtitle(
            self.lbl_batt, f'{bat}%' if bat is not None else '-')
        summary_row = getattr(self, 'lbl_summary', None)
        if summary_row is not None:
            bat_text = f'电量 {bat}%' if bat is not None else '电量 -'
            health_labels = {
                'error': '有错误需要处理',
                'disconnected': '插上 USB 或蓝牙配对即可开始',
                'ready': '音频与触觉已就绪',
                'audio_only': '音频可用，触觉未就绪',
                'initializing': '音频初始化中…',
            }
            health = health_labels.get(
                overview.get('health'), '音频初始化中…')
            _set_row_subtitle(
                summary_row, f'{device_text} · {bat_text} · {health}')
        audio = overview.get('audio') or {}
        events = overview.get('events') or {}
        parts = []
        parts.append('音频输出: ' + (
            '可用' if audio.get('available') else '不可用'))
        backend_name = audio.get('backend')
        if backend_name:
            backend_label = {'pulse': 'Pulse/PipeWire-Pulse',
                             'pipewire': 'PipeWire 原生',
                             'alsa': 'ALSA 直连'}.get(backend_name, backend_name)
            parts.append('后端: ' + backend_label)
        monitor = '系统监听: ' + (
            '可用' if audio.get('monitor') else '不可用')
        if not audio.get('monitor') and audio.get('monitor_error'):
            monitor += '（' + str(audio['monitor_error']) + '）'
        parts.append(monitor)
        parts.append('触觉管线: ' + (
            '运行' if audio.get('haptics') else '停止'))
        parts.append('音频/事件→触觉合成: ' + (
            '开' if self.config.get('haptics_enabled') else '关'))
        if events.get('port'):
            parts.append(f"事件端口: {events['port']}")
        if events.get('error'):
            parts.append('事件服务错误: ' + str(events['error']))
        if overview.get('error'):
            parts.append('错误: ' + str(overview['error']))
        _set_row_subtitle(self.lbl_audio, ' · '.join(parts))
        sink = overview.get('sink') or {}
        warning = sink.get('warning')
        if warning:
            sink_text = str(warning)
        elif sink.get('restored'):
            sink_text = '已恢复原默认输出'
        else:
            default_sink = sink.get('default_sink') or ''
            sink_text = ('当前: ' + default_sink[:26]) if default_sink else '-'
        _set_row_subtitle(self.lbl_sink, sink_text)
        self.btn_sink.set_visible(
            bool(warning and sink.get('can_switch')))
        bridge_info = overview.get('bridge') or {}
        _set_row_subtitle(
            self.lbl_bridge,
            _bridge_status_subtitle(bridge_info))
        mic = overview.get('mic') or {}
        if mic.get('active'):
            mic_parts = ['运行']
            mic_parts.append('降噪: ' + (
                '开' if mic.get('denoise') else '关'))
            if mic.get('rnnoise'):
                mic_parts.append('RNNoise: 开')
            elif (self.config.get('mic_rnnoise')
                  and not mic.get('rnnoise_available', False)):
                mic_parts.append('RNNoise: 不可用')
            else:
                mic_parts.append('RNNoise: 关')
            if mic.get('gate'):
                mic_parts.append(
                    '门控: %g dBFS' % float(
                        mic.get('gate_threshold_db', -80.0)))
            else:
                mic_parts.append('门控: 关')
            mic_parts.append('电平: %.3f' % float(mic.get('level', 0.0)))
            if mic.get('error'):
                mic_parts.append('错误: ' + str(mic['error']))
            _set_row_subtitle(self.lbl_mic, ' · '.join(mic_parts))
        else:
            err = mic.get('error')
            _set_row_subtitle(
                self.lbl_mic,
                '停止' + (' · 错误: ' + str(err) if err else ''))
        hp = getattr(self, '_haptic_page', None)
        if hp is not None:
            try:
                hp.refresh()
            except Exception:
                log.debug('刷新触觉页失败', exc_info=True)
        return True

    def _on_switch_default_sink(self, *_args):
        if self._sink_switch_in_progress:
            return
        app = self.get_application() if hasattr(self, 'get_application') else None
        if app is not None:
            active_fn = getattr(app, '_privileged_operation_active', None)
            if callable(active_fn):
                try:
                    if active_fn():
                        return
                except Exception:
                    pass
        self._sink_switch_in_progress = True
        try:
            self.btn_sink.set_sensitive(False)
        except Exception:
            pass

        def worker():
            if not getattr(app, '_quitting', False):
                try:
                    self.engine.switch_default_sink()
                except Exception:
                    log.debug('切换默认输出失败', exc_info=True)
            GLib.idle_add(self._on_switch_default_sink_done)

        thread = threading.Thread(
            target=worker, daemon=True, name='ds5-switch-default-sink')
        self._sink_switch_thread = thread

        def _on_error(_exc):
            self._sink_switch_in_progress = False
            self._sink_switch_thread = None
            try:
                self.btn_sink.set_sensitive(True)
            except Exception:
                pass

        _start_thread_safely(
            thread, 'ds5-switch-default-sink', _on_error)

    def _on_switch_default_sink_done(self):
        self._sink_switch_in_progress = False
        self._sink_switch_thread = None
        app = self.get_application() if hasattr(self, 'get_application') else None
        if getattr(app, '_quitting', False):
            return False
        try:
            self.btn_sink.set_sensitive(True)
        except Exception:
            pass
        self._update_status()
        return False

    def _page_speaker(self):
        page = self._page()
        g = self._group(
            page, '手柄扬声器',
            '系统输出选「DualSense」时喇叭才发声，其他设备时喇叭静音。')
        g.add(_switch_row(
            '启用硬件输出',
            '关闭时喇叭/耳机硬件静音，不影响握把触觉。',
            self.config, 'speaker_enabled', self._apply,
            registry=self._switch_registry))
        g.add(_combo_row(
            '输出通路',
            '扬声器=手柄内置喇叭；耳机=3.5 mm 耳机口。',
            self.config, 'speaker_output', SPEAKER_OUTPUTS, self._apply))
        g.add(_numeric_row(
            '音量（%）',
            '百分比 0–100%（不是 dB），线性映射硬件音量寄存器。',
            self.config, 'speaker_volume', 0, 100, 1, decimals=0, unit='%',
            on_change=self._apply, flush_callbacks=self._flush_callbacks))
        g.add(_numeric_row(
            '前置增益 preamp（硬件档位 0–7）',
            '硬件档位 0–7（非 % 非 dB），档位 2=+6 dB，仅作用于扬声器。',
            self.config, 'speaker_preamp', 0, 7, 1, decimals=0, unit='档',
            on_change=self._apply, flush_callbacks=self._flush_callbacks))
        return page

    def _page_mic(self):
        page = self._page()
        g = self._group(
            page, '麦克风',
            '链路：麦克风→高通→RNNoise→频谱降噪→噪声门。')
        g.add(_switch_row(
            '降噪',
            '开启高通+频谱降噪+噪声门；关闭直通，噪声门仍按阈值生效。',
            self.config, 'mic_denoise', self._apply,
            registry=self._switch_registry))
        g.add(_switch_row(
            'RNNoise 降噪',
            '神经网络降噪，独立开关；需系统安装 librnnoise。',
            self.config, 'mic_rnnoise', self._apply,
            registry=self._switch_registry))
        g.add(_numeric_row(
            '降噪强度（0–1，无量纲）',
            '0–1 无量纲（非 % 非 dB）；频谱降噪，越高压噪越强，弱语音损失越多。',
            self.config, 'mic_denoise_strength', 0.0, 1.0, 0.05, decimals=2,
            on_change=self._apply, flush_callbacks=self._flush_callbacks))
        g.add(_numeric_row(
            '静音阈值（dBFS）',
            'dBFS，−80 至 −10（−80 关闭）；低于阈值约 150 ms 关门。',
            self.config, 'mic_gate_threshold_db', -80.0, -10.0, 1.0,
            decimals=1, unit='dBFS', on_change=self._apply,
            flush_callbacks=self._flush_callbacks))
        return page

    def _make_diag_icon(self, row, key):
        try:
            icon = Gtk.Image.new_from_icon_name('dialog-warning-symbolic')
        except Exception:
            return
        try:
            icon.set_valign(Gtk.Align.CENTER)
            icon.set_visible(False)
            row.add_prefix(icon)
        except Exception:
            return
        self._diag_icons[key] = icon

    def _set_diag_icon(self, key, severity):
        icon = getattr(self, '_diag_icons', {}).get(key)
        if icon is None:
            return
        for css_class in ('warning', 'error'):
            remove = getattr(icon, 'remove_css_class', None)
            if callable(remove):
                try:
                    remove(css_class)
                except Exception:
                    pass
        if severity is None:
            try:
                icon.set_visible(False)
            except Exception:
                pass
            return
        try:
            icon.set_from_icon_name('dialog-warning-symbolic')
        except Exception:
            pass
        add = getattr(icon, 'add_css_class', None)
        if callable(add):
            try:
                add(severity)
            except Exception:
                pass
        try:
            icon.set_visible(True)
        except Exception:
            pass

    def _page_config(self):
        page = self._page()

        g_status = self._group(
            page, '状态检查', '查看驱动、依赖与系统权限是否已正确配置。')
        self.row_diag_driver = Adw.ActionRow(
            title='驱动配置', subtitle='检测中…')
        self._make_diag_icon(self.row_diag_driver, 'driver')
        g_status.add(self.row_diag_driver)
        self.row_diag_deps = Adw.ActionRow(
            title='运行依赖', subtitle='检测中…')
        self._make_diag_icon(self.row_diag_deps, 'dependencies')
        g_status.add(self.row_diag_deps)
        self.row_diag_perm = Adw.ActionRow(
            title='系统权限', subtitle='检测中…')
        self._make_diag_icon(self.row_diag_perm, 'permission')
        g_status.add(self.row_diag_perm)

        row_detail = Adw.ActionRow(
            title='检测详情', subtitle=_desc('查看完整检测报告与修复命令。'))
        self.btn_diag_detail = Gtk.Button(label='查看')
        self.btn_diag_detail.set_valign(Gtk.Align.CENTER)
        self.btn_diag_detail.set_sensitive(False)
        self.btn_diag_detail.set_tooltip_text('打开完整环境检查报告')
        self.btn_diag_detail.connect('clicked', self._on_show_diag_details)
        row_detail.add_suffix(self.btn_diag_detail)
        g_status.add(row_detail)

        row_refresh = Adw.ActionRow(
            title='重新检测', subtitle=_desc('重新检测驱动、依赖与权限状态。'))
        self.btn_diag_refresh = Gtk.Button(label='检测')
        self.btn_diag_refresh.set_valign(Gtk.Align.CENTER)
        self.btn_diag_refresh.set_tooltip_text('重新扫描本机状态')
        self.btn_diag_refresh.connect(
            'clicked', self._on_refresh_diag_clicked)
        row_refresh.add_suffix(self.btn_diag_refresh)
        g_status.add(row_refresh)

        g_perm = self._group(
            page, '系统权限', '一键配置 udev 规则、helper 与 sudoers。')
        self.row_perm_progress = Adw.ActionRow(
            title='配置进度', subtitle='')
        try:
            self.row_perm_progress.set_visible(False)
        except Exception:
            pass
        g_perm.add(self.row_perm_progress)

        row_setup = Adw.ActionRow(
            title='一键配置系统权限',
            subtitle=_desc('需要输入管理员密码，弹出系统授权窗口。'))
        self.btn_setup = Gtk.Button(label='立即配置')
        self.btn_setup.set_valign(Gtk.Align.CENTER)
        self.btn_setup.set_tooltip_text(
            '请求管理员权限并安装 udev 规则、helper 与 sudoers')
        self.btn_setup.connect('clicked', self._on_setup_permissions)
        row_setup.add_suffix(self.btn_setup)
        g_perm.add(row_setup)

        row_uninstall = Adw.ActionRow(
            title='卸载系统权限',
            subtitle=_desc('移除后蓝牙桥接和设备访问将不可用。'))
        self.btn_uninstall = Gtk.Button(label='卸载')
        self.btn_uninstall.set_valign(Gtk.Align.CENTER)
        self.btn_uninstall.set_tooltip_text('移除系统级权限配置（需要管理员密码）')
        self.btn_uninstall.connect('clicked', self._on_uninstall_permissions)
        row_uninstall.add_suffix(self.btn_uninstall)
        g_perm.add(row_uninstall)

        g_app = self._group(
            page, '应用配置', '恢复默认设置；本地配置位于用户目录。')
        row_reset = Adw.ActionRow(
            title='重置应用配置', subtitle=_desc('恢复默认设置并重启应用。'))
        btn_reset = Gtk.Button(label='重置')
        btn_reset.set_valign(Gtk.Align.CENTER)
        btn_reset.set_tooltip_text('恢复全部设置为默认值')
        btn_reset.connect('clicked', self._on_reset_config)
        row_reset.add_suffix(btn_reset)
        g_app.add(row_reset)

        g_help = self._group(page, '说明', '各项检测与操作的简短说明。')
        g_help.add(Adw.ActionRow(
            title='驱动配置',
            subtitle=_desc('检查 vhci-hcd、hid-playstation 等内核模块。')))
        g_help.add(Adw.ActionRow(
            title='运行依赖',
            subtitle=_desc('列出缺失组件与对应发行版安装命令。')))
        g_help.add(Adw.ActionRow(
            title='系统权限',
            subtitle=_desc('udev 规则、helper 与 sudoers 供设备访问。')))
        g_help.add(Adw.ActionRow(
            title='应用配置',
            subtitle=_desc('保存界面与音频触觉设置，可随时重置。')))
        return page

    def _refresh_diagnostics(self):
        if self._diag_loading:
            self._diag_refresh_pending = True
            return
        self._diag_loading = True
        self._diag_error = None
        self._update_diag_rows()

        def worker():
            report = summary = None
            error = None
            try:
                report, summary = diagnostics.collect_diagnostics()
            except Exception as exc:
                error = str(exc) or exc.__class__.__name__
            GLib.idle_add(self._on_diagnostics_done, report, summary, error)

        def _on_error(exc):
            self._diag_loading = False
            self._diag_refresh_pending = False
            self._diag_report = None
            self._diag_summary = None
            self._diag_error = f'无法启动诊断线程: {exc}'
            self._update_diag_rows()

        thread = threading.Thread(
            target=worker, daemon=True, name='ds5-diagnostics')
        _start_thread_safely(thread, 'ds5-diagnostics', _on_error)

    def _on_diagnostics_done(self, report, summary, error):
        self._diag_loading = False
        if report is not None and summary is not None:
            self._diag_report = report
            self._diag_summary = summary
            self._diag_error = None
        else:
            self._diag_report = None
            self._diag_summary = None
            self._diag_error = error or '未知错误'
        self._update_diag_rows()
        if self._diag_refresh_pending:
            self._diag_refresh_pending = False
            self._refresh_diagnostics()
        return False

    def _update_diag_rows(self):
        if self._diag_loading:
            texts = {
                'driver': '检测中…',
                'dependencies': '检测中…',
                'permission': '检测中…',
            }
        else:
            texts = _diag_status_texts(self._diag_summary, self._diag_error)
        _set_row_subtitle(self.row_diag_driver, texts['driver'])
        _set_row_subtitle(self.row_diag_deps, texts['dependencies'])
        _set_row_subtitle(self.row_diag_perm, texts['permission'])
        self._update_diag_icons()
        self._update_config_warning_indicator()
        self.btn_diag_detail.set_sensitive(
            self._diag_report is not None and not self._diag_loading)
        self.btn_diag_refresh.set_sensitive(
            not self._diag_loading and not getattr(self, '_privileged_busy', False))

    def _update_diag_icons(self):
        states = {
            'driver': None,
            'dependencies': None,
            'permission': None,
        }
        if not self._diag_loading:
            if self._diag_error:
                states = {
                    'driver': 'warning',
                    'dependencies': 'warning',
                    'permission': 'warning',
                }
            elif self._diag_summary:
                summary = self._diag_summary
                driver = summary.get('driver') or {}
                deps = summary.get('dependencies') or {}
                perm = summary.get('permission') or {}
                if not driver.get('ok', True):
                    states['driver'] = 'error'
                if not deps.get('ok', True):
                    states['dependencies'] = 'error'
                if not perm.get('ok', True):
                    if perm.get('missing') or perm.get('outdated'):
                        states['permission'] = 'error'
                    else:
                        states['permission'] = 'warning'
        for key in ('driver', 'dependencies', 'permission'):
            self._set_diag_icon(key, states[key])

    def _update_config_warning_indicator(self):
        button = getattr(self, '_warning_button', None)
        if button is None:
            return
        state = _diagnostics_warning_state(
            self._diag_summary, self._diag_error)
        if state is None:
            try:
                button.set_visible(False)
            except Exception:
                pass
            return
        severity, message = state
        for css_class in ('warning', 'error'):
            remove = getattr(button, 'remove_css_class', None)
            if callable(remove):
                try:
                    remove(css_class)
                except Exception:
                    pass
        add = getattr(button, 'add_css_class', None)
        if callable(add):
            try:
                add(severity)
            except Exception:
                pass
        try:
            button.set_tooltip_text(message)
        except Exception:
            pass
        try:
            button.set_visible(True)
        except Exception:
            pass

    def _on_config_warning_clicked(self, *_args):
        self.show_config_page()

    def show_config_page(self):
        try:
            self.set_visible(True)
            self.present()
        except Exception:
            pass
        stack = getattr(self, '_stack', None)
        if stack is not None:
            setter = getattr(stack, 'set_visible_child_name', None)
            if callable(setter):
                try:
                    setter('config')
                except Exception:
                    log.debug('切换到配置页失败', exc_info=True)

    def set_privileged_busy(self, busy, action='配置'):
        """Lock setup-sensitive controls while an authorized operation runs."""
        self._privileged_busy = bool(busy)
        for attr in ('btn_setup', 'btn_uninstall', 'btn_diag_refresh'):
            button = getattr(self, attr, None)
            if button is None:
                continue
            sensitive = not busy
            if attr == 'btn_diag_refresh':
                sensitive = sensitive and not getattr(
                    self, '_diag_loading', False)
            setter = getattr(button, 'set_sensitive', None)
            if callable(setter):
                try:
                    setter(sensitive)
                except Exception:
                    pass
        row = getattr(self, 'row_perm_progress', None)
        if row is None:
            return
        if busy:
            label = '配置' if action == '配置' else '卸载'
            _set_row_subtitle(
                row,
                f'正在{label}系统权限，请在弹出的授权窗口输入管理员密码…')
            try:
                row.set_visible(True)
            except Exception:
                pass
        else:
            try:
                row.set_visible(False)
            except Exception:
                pass

    def _on_refresh_diag_clicked(self, *_args):
        self._refresh_diagnostics()

    def _on_show_diag_details(self, *_args):
        if self._diag_report is None:
            return
        text = diagnostics.format_details(
            self._diag_report, self._diag_summary)
        if self._diag_dialog is not None:
            try:
                self._diag_dialog.close()
            except Exception:
                pass
        dialog = Adw.Window()
        dialog.set_transient_for(self)
        dialog.set_modal(True)
        dialog.set_title('检测详情')
        dialog.set_default_size(760, 560)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        header = Adw.HeaderBar()
        box.append(header)
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        view = Gtk.TextView()
        view.set_editable(False)
        view.set_cursor_visible(False)
        view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        view.set_left_margin(12)
        view.set_right_margin(12)
        view.set_top_margin(12)
        view.set_bottom_margin(12)
        view.get_buffer().set_text(text)
        scrolled.set_child(view)
        box.append(scrolled)
        dialog.set_content(box)
        dialog.connect('close-request', self._on_diag_dialog_close)
        self._diag_dialog = dialog
        dialog.present()

    def _on_diag_dialog_close(self, dialog):
        if dialog is self._diag_dialog:
            self._diag_dialog = None
        return False

    def _on_setup_permissions(self, *_args):
        app = self.get_application()
        if app is not None:
            app._start_setup_root()

    def _on_uninstall_permissions(self, *_args):
        dialog = _present_message_dialog(
            self, '卸载系统权限？',
            '将停止桥接并移除 udev 规则、helper 与 sudoers。',
            (('cancel', '取消', None),
             ('uninstall', '卸载', 'DESTRUCTIVE')),
            default_response='cancel', close_response='cancel',
            on_response=self._on_uninstall_response)
        self._confirm_dialog = dialog

    def _on_uninstall_response(self, dialog, response):
        if dialog is self._confirm_dialog:
            self._confirm_dialog = None
        try:
            dialog.close()
        except Exception:
            pass
        if response == 'uninstall':
            app = self.get_application()
            if app is not None:
                app._start_uninstall_system()

    def _on_reset_config(self, *_args):
        dialog = _present_message_dialog(
            self, '重置应用配置？',
            '将恢复所有默认设置并重启应用。',
            (('cancel', '取消', None),
             ('reset', '重置', 'DESTRUCTIVE')),
            default_response='cancel', close_response='cancel',
            on_response=self._on_reset_response)
        self._confirm_dialog = dialog

    def _on_reset_response(self, dialog, response):
        if dialog is self._confirm_dialog:
            self._confirm_dialog = None
        try:
            dialog.close()
        except Exception:
            pass
        if response == 'reset':
            app = self.get_application()
            if app is not None:
                app._reset_config_and_restart()


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id='dev.hpsy.DS5Hub')
        self.config = Config()
        self.engine = Engine(self.config)
        self.win = None
        self.tray = None
        self._quitting = False
        self._desktop_integrated = False
        self._setup_prompt_checked = False
        self._setup_dialog = None
        self._setup_result_dialog = None
        self._setup_in_progress = False
        self._uninstall_in_progress = False
        self._signals_installed = False
        self._signal_sources = []
        self._pending_quit_signal = None
        self._quit_signal_requested = False
        self._shutdown_started = False
        self._python_signal_direct = True
        self._installed_python_handlers = {}
        self._previous_python_handlers = {}
        self._engine_lock = threading.Lock()
        self._engine_start_in_progress = False
        self._engine_restart_pending = False
        self._engine_start_cancelled = False
        self._engine_start_thread = None
        self._engine_stop_thread = None
        self._engine_stop_pending = False
        self._engine_stopped = False
        self._engine_stop_error = None
        self._engine_stop_outcome = None
        self._engine_stop_abandon = None
        self._privileged_thread = None

    def do_activate(self):
        self._install_signal_handlers()
        if not self._desktop_integrated:
            self._desktop_integrated = True
            if appimage.is_appimage():
                try:
                    appimage.integrate_desktop()
                except Exception:
                    log.debug('桌面集成失败', exc_info=True)
        if self.win is None:
            self.tray = TrayIcon(
                on_show=self._show_window, on_quit=self._quit_from_tray)
            self.win = MainWindow(self, self.config, self.engine, self.tray)
        self._show_window()
        self._start_engine_async()
        if not self._setup_prompt_checked:
            self._setup_prompt_checked = True
            GLib.idle_add(self._maybe_show_first_run_prompt)

    # ---------- First-run guidance and persistent diagnostics ----------
    def _manual_setup_hint(self):
        return appimage.manual_setup_hint()

    def _set_window_privileged_busy(self, busy, action='配置'):
        win = self.win
        setter = getattr(win, 'set_privileged_busy', None)
        if callable(setter):
            try:
                setter(bool(busy), action)
            except Exception:
                log.debug('更新系统权限操作状态失败', exc_info=True)

    def _show_config_page(self):
        win = self.win
        show = getattr(win, 'show_config_page', None)
        if callable(show):
            try:
                show()
                return
            except Exception:
                log.debug('打开配置页失败', exc_info=True)
        try:
            if win is not None:
                win.set_visible(True)
                win.present()
        except Exception:
            pass

    def _maybe_show_first_run_prompt(self):
        if (self._setup_dialog is not None or self._setup_in_progress
                or self._uninstall_in_progress):
            return False
        show_welcome = appimage.should_show_first_run_prompt()
        if not show_welcome and not appimage.should_offer_setup_prompt():
            return False
        if self.win is None:
            return False
        try:
            needs_setup = bool(appimage.permission_setup_needed())
        except Exception:
            needs_setup = True
        if needs_setup:
            heading = ('首次启动：需要配置系统权限' if show_welcome
                       else '需要配置系统权限')
            body = (
                '欢迎使用 DS5Hub Linux。\n\n'
                '使用前需要完成一次管理员权限配置，用于加载内核模块、'
                '安装 udev 规则并授权访问 DualSense 设备。\n\n'
                '点击「立即配置」后会弹出系统授权窗口，请输入当前账号的 '
                'sudo/管理员密码。\n\n'
                '如果没有正确配置，可随时在顶部「配置」页查看状态并重新配置。')
            responses = (
                ('later', '稍后', None),
                ('configure', '立即配置', 'SUGGESTED'),
            )
            default_response = 'configure'
            close_response = 'later'
        else:
            heading = '欢迎使用 DS5Hub Linux'
            body = (
                '首次启动检查完成：未发现需要立即配置的系统权限问题。\n\n'
                '如果驱动或运行依赖缺失，界面顶部会显示感叹号提示；'
                '也可在顶部「配置」页查看完整检测状态和修复入口。')
            responses = (('ok', '开始使用', 'SUGGESTED'),)
            default_response = 'ok'
            close_response = 'ok'
        dialog = _present_message_dialog(
            self.win, heading, body, responses,
            default_response=default_response, close_response=close_response,
            on_response=self._on_setup_dialog_response)
        self._setup_dialog = dialog
        return False

    def _on_setup_dialog_response(self, dialog, response):
        if dialog is self._setup_dialog:
            self._setup_dialog = None
        try:
            dialog.close()
        except Exception:
            pass
        try:
            appimage.mark_first_run_prompted()
        except Exception:
            log.debug('无法写入首次启动标记', exc_info=True)
        try:
            appimage.mark_prompted()
        except Exception:
            log.debug('无法写入权限配置提示标记', exc_info=True)
        if response == 'configure':
            self._start_setup_root()

    def _privileged_operation_active(self):
        return bool(self._setup_in_progress or self._uninstall_in_progress)

    def _flush_window_values(self):
        if self.win is None:
            return
        flush = getattr(self.win, 'flush_pending_values', None)
        if flush is not None:
            try:
                flush()
            except Exception:
                log.debug('保存待处理设置失败', exc_info=True)

    def _begin_engine_shutdown(self):
        """Mark shutdown/restart terminal state and cancel pending starts."""
        self._quitting = True
        self._engine_restart_pending = False
        self._engine_start_cancelled = True
        self._engine_start_in_progress = False

    def _start_engine_async(self, on_done=None):
        if (self._quitting
                or getattr(self, '_shutdown_started', False)):
            return False
        if self._engine_start_in_progress:
            self._engine_restart_pending = True
            return False
        if self._privileged_operation_active():
            self._engine_restart_pending = True
            return False
        self._engine_restart_pending = False
        self._engine_start_in_progress = True

        def worker():
            ok = False
            skipped = False
            try:
                with self._engine_lock:
                    if (self._quitting
                            or getattr(self, '_shutdown_started', False)
                            or getattr(self, '_engine_start_cancelled', False)
                            or self._privileged_operation_active()):
                        skipped = True
                    else:
                        ok = bool(self.engine.start())
            except Exception:
                log.exception('启动引擎失败')
            GLib.idle_add(self._on_engine_started, ok, on_done, skipped)

        thread = threading.Thread(
            target=worker, daemon=True, name='ds5-engine-start')
        self._engine_start_thread = thread

        def _on_error(_exc):
            self._engine_start_in_progress = False
            self._engine_start_thread = None
            self._engine_restart_pending = False

        return _start_thread_safely(
            thread, 'ds5-engine-start', _on_error)

    def _on_engine_started(self, ok, on_done=None, skipped=False):
        self._engine_start_in_progress = False
        self._engine_start_thread = None
        if (self._quitting
                or getattr(self, '_shutdown_started', False)):
            self._engine_restart_pending = False
        elif skipped:
            self._engine_restart_pending = True
        elif ok:
            self._engine_stopped = False
            self._engine_stop_error = None
        if on_done is not None:
            try:
                on_done(ok)
            except Exception:
                log.debug('处理引擎启动结果失败', exc_info=True)
        if (getattr(self, '_engine_restart_pending', False)
                and not self._quitting
                and not getattr(self, '_shutdown_started', False)
                and not getattr(self, '_engine_start_cancelled', False)
                and not self._privileged_operation_active()):
            self._engine_restart_pending = False
            self._start_engine_async()
        return False

    def _stop_engine(self, timeout=None):
        deadline = None
        if timeout is not None:
            try:
                deadline = time.monotonic() + max(0.0, float(timeout))
            except (TypeError, ValueError):
                deadline = None
        last_remaining = None

        def remaining():
            nonlocal last_remaining
            if deadline is None:
                return None
            try:
                value = max(0.0, deadline - time.monotonic())
            except Exception:
                # A failed/patched clock must not turn a bounded stop into an
                # unbounded wait; keep the last known budget (or zero).
                return 0.0 if last_remaining is None else last_remaining
            last_remaining = value
            return value

        self._engine_restart_pending = False
        start_thread = getattr(self, '_engine_start_thread', None)
        if (start_thread is not None
                and start_thread is not threading.current_thread()):
            alive = getattr(start_thread, 'is_alive', None)
            try:
                if alive is None or alive():
                    wait = remaining()
                    if wait is None:
                        start_thread.join()
                    else:
                        start_thread.join(timeout=wait)
            except Exception:
                pass
            try:
                still_alive = True if alive is None else bool(alive())
            except Exception:
                still_alive = False
            if not still_alive:
                if getattr(self, '_engine_start_thread', None) is start_thread:
                    self._engine_start_thread = None
                self._engine_start_in_progress = False
        wait_background = getattr(
            getattr(self, 'win', None), 'wait_for_background_ops', None)
        if callable(wait_background):
            wait = remaining()
            try:
                if wait is None:
                    wait_background()
                else:
                    wait_background(timeout=wait)
            except TypeError:
                # Duck-typed windows may not accept a timeout argument.
                try:
                    wait_background()
                except Exception:
                    pass
            except Exception:
                pass

        if deadline is None:
            self._engine_stop_pending = True
            self._engine_stop_error = None
            try:
                with self._engine_lock:
                    try:
                        self.engine.stop()
                    except Exception as exc:
                        self._engine_stopped = False
                        self._engine_stop_error = exc
                        raise
                    else:
                        self._engine_stopped = True
                        return True
            finally:
                self._engine_stop_pending = False

        stop_wait = remaining()
        existing = getattr(self, '_engine_stop_thread', None)
        if (existing is not None
                and existing is not threading.current_thread()):
            alive = getattr(existing, 'is_alive', None)
            try:
                existing_alive = True if alive is None else bool(alive())
            except Exception:
                existing_alive = False
            if existing_alive:
                try:
                    if stop_wait is None:
                        existing.join()
                    else:
                        existing.join(timeout=max(0.0, stop_wait))
                except Exception:
                    pass
                try:
                    still_alive = True if alive is None else bool(alive())
                except Exception:
                    still_alive = False
                if still_alive:
                    abandon = getattr(self, '_engine_stop_abandon', None)
                    if abandon is not None:
                        abandon.set()
                    log.warning('停止引擎仍在进行，未在等待预算内完成')
                    return False
                outcome = getattr(self, '_engine_stop_outcome', None) or {}
                error = outcome.get('error')
                if error is not None:
                    raise error
                return bool(outcome.get('ok'))

        outcome = {}
        abandon = threading.Event()
        lock = self._engine_lock
        engine = self.engine
        self._engine_stop_outcome = outcome
        self._engine_stop_abandon = abandon
        self._engine_stop_pending = True
        self._engine_stopped = False
        self._engine_stop_error = None

        def worker():
            acquired = False
            try:
                try:
                    acquired = bool(lock.acquire(
                        timeout=max(0.0, stop_wait)))
                except TypeError:
                    acquired = bool(lock.acquire(False))
                except Exception as exc:
                    outcome['error'] = exc
                    self._engine_stop_error = exc
                    return
                if not acquired:
                    outcome['lock_timeout'] = True
                    self._engine_stop_error = TimeoutError(
                        '等待引擎锁超时，停止引擎未执行')
                    return
                if abandon.is_set():
                    outcome['abandoned'] = True
                    self._engine_stop_error = TimeoutError(
                        '停止引擎超出等待预算，已取消')
                    return
                try:
                    engine.stop()
                except Exception as exc:
                    outcome['error'] = exc
                    self._engine_stop_error = exc
                else:
                    outcome['ok'] = True
                    self._engine_stop_error = None
            finally:
                if acquired:
                    try:
                        lock.release()
                    except Exception:
                        pass
                if self._engine_stop_outcome is outcome:
                    self._engine_stop_pending = False
                    self._engine_stopped = bool(outcome.get('ok'))

        thread = threading.Thread(
            target=worker, daemon=True, name='ds5-engine-stop')
        self._engine_stop_thread = thread

        def _on_error(exc):
            outcome['error'] = exc
            self._engine_stop_error = exc
            if self._engine_stop_outcome is outcome:
                self._engine_stop_pending = False
                self._engine_stopped = False
            abandon.set()

        started = _start_thread_safely(thread, 'ds5-engine-stop', _on_error)
        if not started:
            error = outcome.get('error')
            if error is not None:
                raise error
            return False
        try:
            thread.join(timeout=max(0.0, stop_wait))
        except Exception:
            pass
        alive = getattr(thread, 'is_alive', None)
        try:
            still_alive = True if alive is None else bool(alive())
        except Exception:
            still_alive = False
        if still_alive:
            abandon.set()
            log.warning('停止引擎超过等待预算，已转入后台继续处理')
            return False
        error = outcome.get('error')
        if error is not None:
            raise error
        return bool(outcome.get('ok'))

    def _start_setup_root(self):
        if self._setup_in_progress or self._uninstall_in_progress:
            return
        self._setup_in_progress = True
        self._set_window_privileged_busy(True, '配置')

        def worker():
            try:
                ok, message = appimage.run_setup_root()
            except Exception as exc:
                ok, message = False, str(exc)
            GLib.idle_add(self._on_setup_finished, bool(ok), str(message))

        thread = threading.Thread(
            target=worker, daemon=True, name='ds5-setup-root')
        self._privileged_thread = thread

        def _on_error(exc):
            self._setup_in_progress = False
            self._privileged_thread = None
            self._set_window_privileged_busy(False, '配置')
            try:
                self._show_privileged_result(
                    '配置', False, f'无法启动系统权限配置: {exc}',
                    hint_on_failure=True)
            except Exception:
                log.debug('无法显示权限配置错误', exc_info=True)
            if (getattr(self, '_engine_restart_pending', False)
                    and not self._quitting):
                self._start_engine_async()

        _start_thread_safely(thread, 'ds5-setup-root', _on_error)

    def _on_setup_finished(self, ok, message):
        self._setup_in_progress = False
        self._privileged_thread = None
        self._set_window_privileged_busy(False, '配置')
        try:
            self._show_setup_result(bool(ok), str(message))
        except Exception:
            log.debug('无法显示权限配置结果', exc_info=True)
        if (getattr(self, '_engine_restart_pending', False)
                and not self._quitting):
            self._start_engine_async()
        self._refresh_diagnostics_ui()
        return False

    def _start_uninstall_system(self):
        if self._setup_in_progress or self._uninstall_in_progress:
            return
        self._uninstall_in_progress = True
        self._engine_start_cancelled = True
        self._set_window_privileged_busy(True, '卸载')

        def worker():
            # Do not block the GTK main thread; wait for any background sink
            # switch from this worker before tearing down the engine.  The
            # worker also joins the engine lock so an in-flight start either
            # skips (privileged flag/cancel token) or finishes before stop.
            wait_background = getattr(
                getattr(self, 'win', None), 'wait_for_background_ops', None)
            if callable(wait_background):
                try:
                    wait_background()
                except Exception:
                    log.debug('等待后台操作失败', exc_info=True)
            try:
                # Restore the Bluetooth HID driver and unhide nodes while the
                # privileges and helpers are still installed.
                with self._engine_lock:
                    self.engine.stop()
            except Exception:
                log.debug('卸载前停止引擎失败', exc_info=True)
            try:
                ok, message = appimage.run_uninstall_system()
            except Exception as exc:
                ok, message = False, str(exc)
            GLib.idle_add(
                self._on_uninstall_finished, bool(ok), str(message))

        thread = threading.Thread(
            target=worker, daemon=True, name='ds5-uninstall-system')
        self._privileged_thread = thread

        def _on_error(exc):
            self._uninstall_in_progress = False
            self._engine_start_cancelled = False
            self._privileged_thread = None
            self._set_window_privileged_busy(False, '卸载')
            try:
                self._show_privileged_result(
                    '卸载', False, f'无法启动系统权限卸载: {exc}')
            except Exception:
                log.debug('无法显示权限卸载错误', exc_info=True)
            if (getattr(self, '_engine_restart_pending', False)
                    and not self._quitting):
                self._start_engine_async()

        _start_thread_safely(thread, 'ds5-uninstall-system', _on_error)

    def _on_uninstall_finished(self, ok, message):
        self._uninstall_in_progress = False
        self._privileged_thread = None
        self._engine_start_cancelled = False
        self._set_window_privileged_busy(False, '卸载')
        try:
            self._show_privileged_result('卸载', bool(ok), str(message))
        except Exception:
            log.debug('无法显示权限卸载结果', exc_info=True)
        if not self._quitting:
            self._start_engine_async()
        self._refresh_diagnostics_ui()
        return False

    def _refresh_diagnostics_ui(self):
        if self.win is not None:
            try:
                self.win._refresh_diagnostics()
            except Exception:
                log.debug('刷新诊断状态失败', exc_info=True)

    def _show_setup_result(self, ok, message):
        self._show_privileged_result('配置', ok, message, hint_on_failure=True)

    def _present_result_dialog(self, heading, body, *, open_config=False):
        if self.win is None:
            return None
        if open_config:
            responses = (
                ('ok', '知道了', None),
                ('open_config', '打开配置页', 'SUGGESTED'),
            )
            default_response = 'open_config'
            close_response = 'ok'
        else:
            responses = (('ok', '好的', None),)
            default_response = 'ok'
            close_response = 'ok'
        dialog = _present_message_dialog(
            self.win, heading, body, responses,
            default_response=default_response, close_response=close_response,
            on_response=self._on_result_dialog_response)
        self._setup_result_dialog = dialog
        return dialog

    def _show_operation_in_progress_dialog(self, body):
        if self.win is not None:
            try:
                self.win.set_visible(True)
                self.win.present()
            except Exception:
                pass
        if self._setup_result_dialog is not None:
            try:
                self._setup_result_dialog.present()
                return self._setup_result_dialog
            except Exception:
                pass
        return self._present_result_dialog('操作进行中', body)

    def _show_privileged_result(self, action, ok, message,
                                hint_on_failure=False):
        if self.win is None:
            return
        if ok:
            heading = f'系统权限{action}完成'
            if action == '卸载':
                body = '系统级权限配置已移除。'
            else:
                body = message or f'系统权限{action}完成。'
            self._present_result_dialog(heading, body)
            return
        heading = f'系统权限{action}失败'
        body = message or f'系统权限{action}失败。'
        if hint_on_failure:
            body = body + '\n\n可打开「配置」页查看状态并重新配置。'
            hint = self._manual_setup_hint()
            if hint and hint not in body:
                body = f'{body}\n\n也可在终端运行: {hint}'
        self._present_result_dialog(heading, body, open_config=True)

    def _reset_config_and_restart(self):
        if self._quitting:
            return
        if self._setup_in_progress or self._uninstall_in_progress:
            self._present_result_dialog(
                '操作进行中', '请等待系统权限操作完成后再重置配置。')
            return
        self._flush_window_values()
        try:
            self.config.reset()
        except Exception as exc:
            log.exception('重置配置失败')
            self._present_result_dialog(
                '重置配置失败', str(exc) or '无法保存默认配置。')
            return
        self._restart_application()

    def _restart_application(self):
        if self._quitting:
            return
        self._begin_engine_shutdown()
        self._flush_window_values()
        try:
            stopped = self._stop_engine(timeout=SHUTDOWN_WAIT_BUDGET)
        except Exception:
            log.exception('停止引擎失败')
            stopped = False
        if not stopped:
            log.warning('重启前停止引擎未在预算内确认完成，继续重启应用')
        try:
            if self.tray is not None:
                self.tray.close()
        except Exception:
            log.debug('关闭托盘失败', exc_info=True)
        try:
            self._remove_signal_sources()
        except Exception:
            log.debug('清理退出信号源失败', exc_info=True)
        argv = [sys.executable]
        if getattr(getattr(sys, 'flags', None), 'no_user_site', 0):
            argv.append('-s')
        argv.extend(['-m', 'ui.app'])
        try:
            os.execv(sys.executable, argv)
        except Exception:
            log.exception('重启应用失败')
            self.quit()

    def _on_result_dialog_response(self, dialog, response):
        if dialog is self._setup_result_dialog:
            self._setup_result_dialog = None
        try:
            dialog.close()
        except Exception:
            pass
        if response == 'open_config':
            self._show_config_page()

    def _show_window(self):
        if self.win is None:
            return
        self.win.set_visible(True)
        self.win.present()

    def _request_quit(self, force=False):
        if self._quitting:
            return
        if not force and self._privileged_operation_active():
            self._show_operation_in_progress_dialog(
                '请等待系统权限操作完成后再退出。')
            return
        self._begin_engine_shutdown()
        if self.win is not None:
            self.win.close()
        else:
            self.quit()

    def _quit_from_tray(self):
        self._request_quit()

    def _on_quit_signal(self, *_args):
        if not self._quitting:
            log.info('收到退出信号，正在清理并退出')
        # Signals must always be able to terminate the process, even while a
        # privileged operation is running.
        self._request_quit(force=True)
        # Keep the GLib unix-signal source installed until do_shutdown()
        # removes it so a second signal during cleanup is not unhandled.
        return True

    def _cancel_active_privileged_setup(self):
        """Ask ds5.appimage to terminate any active privileged subprocess."""
        cancel = getattr(appimage, 'cancel_active_setup', None)
        if not callable(cancel):
            return False
        try:
            return bool(cancel())
        except Exception:
            log.debug('取消活动系统权限操作失败', exc_info=True)
            return False

    def _terminate_immediately(self, signum):
        try:
            sig = int(signum)
        except (TypeError, ValueError):
            sig = int(getattr(signal, 'SIGTERM', 15))
        # Do not leave a root helper running when we bypass normal shutdown.
        try:
            self._cancel_active_privileged_setup()
        except Exception:
            pass
        try:
            os._exit(128 + sig)
        except Exception:
            pass

    def _handle_signal_sync(self, signum):
        """Handle a POSIX signal in the Python main thread.

        The first signal starts the normal (forced) quit flow.  A repeated
        signal while already quitting/shutting down escalates to an immediate
        ``os._exit(128 + signum)`` so cleanup blocked on a slow subprocess or
        thread cannot swallow termination requests.
        """
        if (getattr(self, '_quitting', False)
                or getattr(self, '_shutdown_started', False)
                or getattr(self, '_quit_signal_requested', False)
                or getattr(self, '_pending_quit_signal', None) is not None):
            self._terminate_immediately(signum)
            return
        self._quit_signal_requested = True
        if not getattr(self, '_quitting', False):
            log.info('收到退出信号，正在清理并退出')
        self._request_quit(force=True)

    def _signal_handler(self, signum, _frame):
        # Python signal handler.  With GLib unix-signal sources available we
        # install this handler after them so Python owns the OS handler and
        # repeated signals can be escalated even while do_shutdown() blocks.
        # In the no-GLib fallback only record a flag (no GLib/alloc/log calls);
        # a pre-installed timeout source polls and dispatches it.
        if (getattr(self, '_python_signal_direct', False)
                or getattr(self, '_quitting', False)
                or getattr(self, '_shutdown_started', False)
                or getattr(self, '_quit_signal_requested', False)
                or getattr(self, '_pending_quit_signal', None) is not None):
            self._handle_signal_sync(signum)
            return
        self._pending_quit_signal = signum

    def _poll_pending_quit_signal(self):
        signum = self._pending_quit_signal
        if signum is not None:
            self._pending_quit_signal = None
            self._handle_signal_sync(signum)
        return True

    def _install_python_signal_handlers(self, handler):
        previous = {}
        installed = {}
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            try:
                previous[sig] = signal.getsignal(sig)
            except Exception:
                previous[sig] = None
            try:
                signal.signal(sig, handler)
                installed[sig] = handler
            except Exception:
                log.debug('注册 Python 退出信号处理失败: %s', sig,
                          exc_info=True)
        self._previous_python_handlers = previous
        self._installed_python_handlers = installed

    def _restore_python_signal_handlers(self):
        handlers = getattr(self, '_installed_python_handlers', None) or {}
        previous = getattr(self, '_previous_python_handlers', None) or {}
        self._installed_python_handlers = {}
        self._previous_python_handlers = {}
        for sig, handler in handlers.items():
            try:
                current = signal.getsignal(sig)
            except Exception:
                current = handler
            if current is not handler:
                continue
            if sig not in previous or previous[sig] is None:
                continue
            try:
                signal.signal(sig, previous[sig])
            except Exception:
                pass

    def _install_signal_handlers(self):
        if self._signals_installed:
            return
        self._signals_installed = True
        signals = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
        unix_signal_add = getattr(GLib, 'unix_signal_add', None)
        use_glib = unix_signal_add is not None
        self._python_signal_direct = bool(use_glib)
        if use_glib:
            for sig in signals:
                try:
                    source_id = unix_signal_add(
                        GLib.PRIORITY_DEFAULT, int(sig), self._on_quit_signal)
                    if source_id:
                        self._signal_sources.append(source_id)
                except Exception:
                    log.debug('注册退出信号处理失败: %s', sig, exc_info=True)
        # Install a Python-level handler as well: the GLib source is not
        # dispatched while do_shutdown() blocks, so repeated SIGTERM/SIGINT
        # must be visible to Python directly.
        self._install_python_signal_handlers(self._signal_handler)
        if use_glib:
            return
        timeout_add = getattr(GLib, 'timeout_add', None)
        if timeout_add is not None:
            try:
                source_id = timeout_add(100, self._poll_pending_quit_signal)
                if source_id:
                    self._signal_sources.append(source_id)
            except Exception:
                log.debug('注册退出信号轮询失败', exc_info=True)

    def _remove_signal_sources(self):
        sources, self._signal_sources = self._signal_sources, []
        remove = getattr(GLib, 'source_remove', None)
        for source_id in sources:
            if remove is not None:
                try:
                    remove(source_id)
                except Exception:
                    pass
        self._restore_python_signal_handlers()
        self._pending_quit_signal = None
        self._python_signal_direct = False
        self._signals_installed = False

    def _shutdown_privileged_thread(self):
        privileged_thread = getattr(self, '_privileged_thread', None)
        if (privileged_thread is None
                or privileged_thread is threading.current_thread()):
            return
        alive = getattr(privileged_thread, 'is_alive', None)
        try:
            if alive is None or alive():
                privileged_thread.join(
                    timeout=PRIVILEGED_SHUTDOWN_JOIN_TIMEOUT)
        except Exception:
            log.debug('等待系统权限操作线程失败', exc_info=True)
        try:
            still_alive = True if alive is None else bool(alive())
        except Exception:
            still_alive = False
        if not still_alive:
            return
        if not self._cancel_active_privileged_setup():
            return
        try:
            if alive is None or alive():
                privileged_thread.join(
                    timeout=PRIVILEGED_CANCEL_JOIN_TIMEOUT)
        except Exception:
            log.debug('等待取消系统权限操作线程失败', exc_info=True)

    def do_shutdown(self):
        self._shutdown_started = True
        self._begin_engine_shutdown()
        started = time.monotonic()
        self._flush_window_values()
        try:
            self._shutdown_privileged_thread()
        except Exception:
            log.debug('清理系统权限操作线程失败', exc_info=True)
        remaining = max(
            0.0, SHUTDOWN_WAIT_BUDGET - (time.monotonic() - started))
        try:
            stopped = self._stop_engine(timeout=remaining)
        except Exception:
            log.exception('停止引擎失败')
        else:
            if not stopped:
                log.warning('退出时停止引擎未在预算内确认完成，继续关闭界面')
        finally:
            try:
                if self.tray is not None:
                    self.tray.close()
            finally:
                try:
                    self._remove_signal_sources()
                except Exception:
                    log.debug('清理退出信号源失败', exc_info=True)
                Adw.Application.do_shutdown(self)


def main():
    GLib.set_prgname('dev.hpsy.DS5Hub')
    app = App()
    return app.run(None)


if __name__ == '__main__':
    raise SystemExit(main())
