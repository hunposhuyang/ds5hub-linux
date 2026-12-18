"""GTK4 / libadwaita control panel for the DualSense toolkit."""
import logging
import math
import os
import signal
import sys
import threading

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from ds5 import __version__, appimage, diagnostics  # noqa: E402
from ds5.config import Config  # noqa: E402
from ds5.engine import Engine  # noqa: E402
from ui.tray import TrayIcon  # noqa: E402

SPEAKER_OUTPUTS = ('扬声器', '耳机')
MAX_DESC_CHARS = 40
log = logging.getLogger(__name__)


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


def _bridge_status_subtitle(state, bridge=None):
    br = state.get('bridge')
    if br == 'running':
        extra = ''
        backend = getattr(bridge, 'backend', None)
        if backend is not None:
            try:
                extra = (f" · mic {backend.mic_packets} 包 / "
                         f"{backend.mic_enabled and '开' or '关'}")
            except Exception:
                extra = ''
        return '运行中（虚拟 USB）' + extra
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


def _numeric_row(title, subtitle, config, key, lo, hi, step, decimals=0,
                 unit='', on_change=None):
    """ActionRow with slider, +/- buttons and an Enter-to-apply value entry.

    The entry is the authoritative display of the current value and unit;
    the slider keeps drag control, the buttons nudge by one step.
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

    def apply(value, from_scale=False):
        nonlocal current, syncing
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
        if changed:
            config.set(key, current)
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


def _switch_row(title, subtitle, config, key, on_change=None):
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

    def handler(_switch, _state):
        config.set(key, bool(switch.get_active()))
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
        content.append(stack)

        for page, name, title, icon in (
                (self._page_overview(), 'overview', '总览', 'audio-speakers-symbolic'),
                (self._page_speaker(), 'speaker', '扬声器', 'audio-volume-high-symbolic'),
                (self._page_mic(), 'mic', '麦克风', 'audio-input-microphone-symbolic'),
                (self._page_config(), 'config', '配置', 'emblem-system-symbolic')):
            child = stack.add_titled(page, name, title)
            child.set_icon_name(icon)
        self._refresh_diagnostics()

    # ---------- helpers ----------
    def _on_close_request(self, *_args):
        app = self.get_application()
        if getattr(app, '_quitting', False):
            return False
        if (self.config.get('minimize_to_tray')
                and self.tray is not None and self.tray.available):
            self.set_visible(False)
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
        if eng.link is None:
            return
        try:
            eng._apply_speaker()
        except Exception:
            pass

    # ---------- pages ----------
    def _page_overview(self):
        page = self._page()
        g = self._group(page, '连接')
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
            self.config, 'haptics_enabled', self._apply))
        g2.add(_switch_row(
            '手柄扬声器 / 耳机输出',
            '控制手柄喇叭/耳机输出；关闭仅静音硬件，不影响握把触觉。',
            self.config, 'speaker_enabled', self._apply))
        g2.add(_switch_row(
            '麦克风降噪',
            '开启高通+频谱降噪+噪声门；关闭直通，噪声门仍按阈值生效。',
            self.config, 'mic_denoise', self._apply))
        g2.add(_switch_row(
            '蓝牙自动桥接',
            '蓝牙手柄自动虚拟成 USB 手柄（含虚拟声卡/麦克风）。',
            self.config, 'bridge_auto'))
        g2.add(_switch_row(
            '关闭时最小化到托盘',
            '关闭窗口时隐藏到托盘后台运行。',
            self.config, 'minimize_to_tray'))

        g_about = self._group(page, '版本与致谢')
        g_about.add(Adw.ActionRow(
            title='关于',
            subtitle=f'DualSense Linux {__version__}'))
        g_about.add(Adw.ActionRow(
            title='致谢',
            subtitle='借鉴并感谢 PS5Haptics、DS5-USBIP 项目'))

        GLib.timeout_add(300, self._update_status)
        return page

    def _update_status(self):
        st = self.engine.status
        if self.engine.link is not None:
            dev = self.engine.link.dev
            model = 'DualSense Edge' if dev.product == 0x0DF2 else 'DualSense'
            kind = '蓝牙(虚拟USB)' if dev.virtual else dev.bus.upper()
            self.lbl_dev.set_subtitle(f'{model} · {kind} · {dev.path} · {dev.product:04x}')
        else:
            self.lbl_dev.set_subtitle('未连接')
        bat = st.get('battery')
        self.lbl_batt.set_subtitle(f'{bat}%' if bat is not None else '-')
        parts = []
        parts.append('音频输出: ' + ('可用' if st.get('audio') else '不可用'))
        backend_name = st.get('audio_backend')
        if backend_name:
            backend_label = {'pulse': 'Pulse/PipeWire-Pulse',
                             'pipewire': 'PipeWire 原生',
                             'alsa': 'ALSA 直连'}.get(backend_name, backend_name)
            parts.append('后端: ' + backend_label)
        monitor = '系统监听: ' + ('可用' if st.get('monitor') else '不可用')
        if not st.get('monitor') and st.get('monitor_error'):
            monitor += '（' + str(st['monitor_error']) + '）'
        parts.append(monitor)
        parts.append('触觉管线: ' + ('运行' if st.get('haptics') else '停止'))
        parts.append('音频/事件→触觉合成: ' + (
            '开' if self.config.get('haptics_enabled') else '关'))
        if st.get('event_port'):
            parts.append(f"事件端口: {st['event_port']}")
        if st.get('event_error'):
            parts.append('事件服务错误: ' + str(st['event_error']))
        if st.get('error'):
            parts.append('错误: ' + str(st['error']))
        self.lbl_audio.set_subtitle(' · '.join(parts))
        warning = st.get('default_sink_warning')
        if warning:
            sink_text = str(warning)
        elif st.get('default_sink_restored'):
            sink_text = '已恢复原默认输出'
        else:
            default_sink = st.get('default_sink') or ''
            sink_text = ('当前: ' + default_sink[:26]) if default_sink else '-'
        self.lbl_sink.set_subtitle(sink_text)
        self.btn_sink.set_visible(
            bool(warning and st.get('can_switch_default_sink')))
        self.lbl_bridge.set_subtitle(_bridge_status_subtitle(
            st, getattr(self.engine, '_bridge', None)))
        if st.get('mic'):
            mic_parts = ['运行']
            mic_parts.append('降噪: ' + ('开' if st.get('mic_denoise') else '关'))
            if st.get('mic_rnnoise'):
                mic_parts.append('RNNoise: 开')
            elif (self.config.get('mic_rnnoise')
                  and not st.get('mic_rnnoise_available', False)):
                mic_parts.append('RNNoise: 不可用')
            else:
                mic_parts.append('RNNoise: 关')
            if st.get('mic_gate'):
                mic_parts.append(
                    '门控: %g dBFS' % float(st.get('mic_gate_threshold_db', -80.0)))
            else:
                mic_parts.append('门控: 关')
            mic_parts.append('电平: %.3f' % float(st.get('mic_level', 0.0)))
            if st.get('mic_error'):
                mic_parts.append('错误: ' + str(st['mic_error']))
            self.lbl_mic.set_subtitle(' · '.join(mic_parts))
        else:
            err = st.get('mic_error')
            self.lbl_mic.set_subtitle(
                '停止' + (' · 错误: ' + str(err) if err else ''))
        return True

    def _on_switch_default_sink(self, *_args):
        try:
            self.engine.switch_default_sink()
        except Exception:
            log.debug('切换默认输出失败', exc_info=True)
        self._update_status()

    def _page_speaker(self):
        page = self._page()
        g = self._group(
            page, '手柄扬声器',
            '系统输出选「DualSense」时喇叭才发声，其他设备时喇叭静音。')
        g.add(_switch_row(
            '启用硬件输出',
            '关闭时喇叭/耳机硬件静音，不影响握把触觉。',
            self.config, 'speaker_enabled', self._apply))
        g.add(_combo_row(
            '输出通路',
            '扬声器=手柄内置喇叭；耳机=3.5 mm 耳机口。',
            self.config, 'speaker_output', SPEAKER_OUTPUTS, self._apply))
        g.add(_numeric_row(
            '音量（%）',
            '百分比 0–100%（不是 dB），线性映射硬件音量寄存器。',
            self.config, 'speaker_volume', 0, 100, 1, decimals=0, unit='%',
            on_change=self._apply))
        g.add(_numeric_row(
            '前置增益 preamp（硬件档位 0–7）',
            '硬件档位 0–7（非 % 非 dB），档位 2=+6 dB，仅作用于扬声器。',
            self.config, 'speaker_preamp', 0, 7, 1, decimals=0, unit='档',
            on_change=self._apply))
        return page

    def _page_mic(self):
        page = self._page()
        g = self._group(
            page, '麦克风',
            '链路：麦克风→高通→RNNoise→频谱降噪→噪声门。')
        g.add(_switch_row(
            '降噪',
            '开启高通+频谱降噪+噪声门；关闭直通，噪声门仍按阈值生效。',
            self.config, 'mic_denoise', self._apply))
        g.add(_switch_row(
            'RNNoise 降噪',
            '神经网络降噪，独立开关；需系统安装 librnnoise。',
            self.config, 'mic_rnnoise', self._apply))
        g.add(_numeric_row(
            '降噪强度（0–1，无量纲）',
            '0–1 无量纲（非 % 非 dB）；频谱降噪，越高压噪越强，弱语音损失越多。',
            self.config, 'mic_denoise_strength', 0.0, 1.0, 0.05, decimals=2,
            on_change=self._apply))
        g.add(_numeric_row(
            '静音阈值（dBFS）',
            'dBFS，−80 至 −10（−80 关闭）；低于阈值约 150 ms 关门。',
            self.config, 'mic_gate_threshold_db', -80.0, -10.0, 1.0,
            decimals=1, unit='dBFS', on_change=self._apply))
        return page

    def _page_config(self):
        page = self._page()

        g_status = self._group(
            page, '状态检查', '检测本机驱动、依赖与系统权限。')
        self.row_diag_driver = Adw.ActionRow(
            title='驱动配置', subtitle='检测中…')
        g_status.add(self.row_diag_driver)
        self.row_diag_deps = Adw.ActionRow(
            title='运行依赖', subtitle='检测中…')
        g_status.add(self.row_diag_deps)
        self.row_diag_perm = Adw.ActionRow(
            title='系统权限', subtitle='检测中…')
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
            page, '系统权限', '重装或移除 udev 规则、helper 与 sudoers。')
        row_setup = Adw.ActionRow(
            title='重新配置权限',
            subtitle=_desc('通过管理员授权重装 udev 规则与 helper。'))
        btn_setup = Gtk.Button(label='配置')
        btn_setup.set_valign(Gtk.Align.CENTER)
        btn_setup.set_tooltip_text('重新执行系统权限配置')
        btn_setup.connect('clicked', self._on_setup_permissions)
        row_setup.add_suffix(btn_setup)
        g_perm.add(row_setup)

        row_uninstall = Adw.ActionRow(
            title='卸载系统权限',
            subtitle=_desc('移除 udev 规则、helper 与 sudoers。'))
        btn_uninstall = Gtk.Button(label='卸载')
        btn_uninstall.set_valign(Gtk.Align.CENTER)
        btn_uninstall.set_tooltip_text('移除系统级权限配置')
        btn_uninstall.connect('clicked', self._on_uninstall_permissions)
        row_uninstall.add_suffix(btn_uninstall)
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

        threading.Thread(target=worker, daemon=True).start()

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
        self.row_diag_driver.set_subtitle(texts['driver'])
        self.row_diag_deps.set_subtitle(texts['dependencies'])
        self.row_diag_perm.set_subtitle(texts['permission'])
        self.btn_diag_detail.set_sensitive(
            self._diag_report is not None and not self._diag_loading)
        self.btn_diag_refresh.set_sensitive(not self._diag_loading)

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
        dialog = Adw.MessageDialog(
            transient_for=self,
            heading='卸载系统权限？',
            body='将停止桥接并移除 udev 规则、helper 与 sudoers。')
        dialog.add_response('cancel', '取消')
        dialog.add_response('uninstall', '卸载')
        dialog.set_response_appearance(
            'uninstall', Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response('cancel')
        dialog.set_close_response('cancel')
        dialog.connect('response', self._on_uninstall_response)
        self._confirm_dialog = dialog
        dialog.present()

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
        dialog = Adw.MessageDialog(
            transient_for=self,
            heading='重置应用配置？',
            body='将恢复所有默认设置并重启应用。')
        dialog.add_response('cancel', '取消')
        dialog.add_response('reset', '重置')
        dialog.set_response_appearance(
            'reset', Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response('cancel')
        dialog.set_close_response('cancel')
        dialog.connect('response', self._on_reset_response)
        self._confirm_dialog = dialog
        dialog.present()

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
        super().__init__(application_id='dev.hpsy.DualSense')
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
        self.engine.start()
        if not self._setup_prompt_checked:
            self._setup_prompt_checked = True
            GLib.idle_add(self._maybe_prompt_system_setup)

    # ---------- AppImage first-run permission guidance ----------
    def _manual_setup_hint(self):
        return appimage.manual_setup_hint()

    def _maybe_prompt_system_setup(self):
        if (self._setup_dialog is not None or self._setup_in_progress
                or self._uninstall_in_progress):
            return False
        # Headless/SSH sessions and non-AppImage launches must not prompt.
        if not appimage.should_offer_setup_prompt():
            return False
        if self.win is None:
            return False
        dialog = Adw.MessageDialog(
            transient_for=self.win,
            heading='需要配置系统权限',
            body='蓝牙桥接与 DualSense 设备权限需要一次管理员配置。')
        dialog.add_response('later', '稍后')
        dialog.add_response('configure', '立即配置')
        dialog.set_response_appearance(
            'configure', Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response('configure')
        dialog.set_close_response('later')
        dialog.connect('response', self._on_setup_dialog_response)
        self._setup_dialog = dialog
        dialog.present()
        return False

    def _on_setup_dialog_response(self, dialog, response):
        if dialog is self._setup_dialog:
            self._setup_dialog = None
        try:
            dialog.close()
        except Exception:
            pass
        if response == 'configure':
            self._start_setup_root()
        else:
            try:
                appimage.mark_prompted()
            except Exception:
                log.debug('无法写入权限提示标记', exc_info=True)

    def _start_setup_root(self):
        if self._setup_in_progress or self._uninstall_in_progress:
            return
        self._setup_in_progress = True

        def worker():
            try:
                ok, message = appimage.run_setup_root()
            except Exception as exc:
                ok, message = False, str(exc)
            GLib.idle_add(self._on_setup_finished, bool(ok), str(message))

        threading.Thread(target=worker, daemon=True).start()

    def _on_setup_finished(self, ok, message):
        self._setup_in_progress = False
        try:
            # Either the setup succeeded (permission check is now false) or
            # it failed/was cancelled: do not nag again on every launch.
            appimage.mark_prompted()
        except Exception:
            log.debug('无法写入权限提示标记', exc_info=True)
        try:
            self._show_setup_result(bool(ok), str(message))
        except Exception:
            log.debug('无法显示权限配置结果', exc_info=True)
        self._refresh_diagnostics_ui()
        return False

    def _start_uninstall_system(self):
        if self._setup_in_progress or self._uninstall_in_progress:
            return
        self._uninstall_in_progress = True

        def worker():
            try:
                # Restore the Bluetooth HID driver and unhide nodes while the
                # privileges and helpers are still installed.
                self.engine.stop()
            except Exception:
                log.debug('卸载前停止引擎失败', exc_info=True)
            try:
                ok, message = appimage.run_uninstall_system()
            except Exception as exc:
                ok, message = False, str(exc)
            GLib.idle_add(
                self._on_uninstall_finished, bool(ok), str(message))

        threading.Thread(target=worker, daemon=True).start()

    def _on_uninstall_finished(self, ok, message):
        self._uninstall_in_progress = False
        if ok:
            try:
                # Do not nag for permission setup again after an explicit
                # uninstall on the next AppImage launch.
                appimage.mark_prompted()
            except Exception:
                log.debug('无法写入权限提示标记', exc_info=True)
        try:
            self._show_privileged_result('卸载', bool(ok), str(message))
        except Exception:
            log.debug('无法显示权限卸载结果', exc_info=True)
        if not self._quitting:
            try:
                self.engine.start()
            except Exception:
                log.exception('卸载后重启引擎失败')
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

    def _present_result_dialog(self, heading, body):
        if self.win is None:
            return None
        dialog = Adw.MessageDialog(
            transient_for=self.win, heading=heading, body=body)
        dialog.add_response('ok', '好的')
        dialog.set_default_response('ok')
        dialog.set_close_response('ok')
        dialog.connect('response', self._on_result_dialog_response)
        self._setup_result_dialog = dialog
        dialog.present()
        return dialog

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
        else:
            heading = f'系统权限{action}失败'
            body = message or f'系统权限{action}失败。'
            if hint_on_failure:
                hint = self._manual_setup_hint()
                if hint and hint not in body:
                    body = f'{body}\n\n可在终端运行: {hint}'
        self._present_result_dialog(heading, body)

    def _reset_config_and_restart(self):
        if self._quitting:
            return
        if self._setup_in_progress or self._uninstall_in_progress:
            self._present_result_dialog(
                '操作进行中', '请等待系统权限操作完成后再重置配置。')
            return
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
        self._quitting = True
        try:
            self.engine.stop()
        except Exception:
            log.exception('停止引擎失败')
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

    def _on_result_dialog_response(self, dialog, _response):
        if dialog is self._setup_result_dialog:
            self._setup_result_dialog = None
        try:
            dialog.close()
        except Exception:
            pass

    def _show_window(self):
        if self.win is None:
            return
        self.win.set_visible(True)
        self.win.present()

    def _request_quit(self):
        if self._quitting:
            return
        self._quitting = True
        if self.win is not None:
            self.win.close()
        else:
            self.quit()

    def _quit_from_tray(self):
        self._request_quit()

    def _on_quit_signal(self, *_args):
        if not self._quitting:
            log.info('收到退出信号，正在清理并退出')
        self._request_quit()
        # Keep the GLib unix-signal source installed until do_shutdown()
        # removes it so a second signal during cleanup is not unhandled.
        return True

    def _signal_handler(self, signum, _frame):
        # Python signal handler fallback: only set a flag (no GLib/alloc/log
        # calls).  A pre-installed timeout source polls and dispatches it.
        self._pending_quit_signal = signum

    def _poll_pending_quit_signal(self):
        if self._pending_quit_signal is not None:
            self._pending_quit_signal = None
            self._on_quit_signal()
        return True

    def _install_signal_handlers(self):
        if self._signals_installed:
            return
        self._signals_installed = True
        signals = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
        unix_signal_add = getattr(GLib, 'unix_signal_add', None)
        if unix_signal_add is not None:
            for sig in signals:
                try:
                    source_id = unix_signal_add(
                        GLib.PRIORITY_DEFAULT, int(sig), self._on_quit_signal)
                    if source_id:
                        self._signal_sources.append(source_id)
                except Exception:
                    log.debug('注册退出信号处理失败: %s', sig, exc_info=True)
            return
        for sig in signals:
            try:
                signal.signal(sig, self._signal_handler)
            except Exception:
                log.debug('注册退出信号处理失败: %s', sig, exc_info=True)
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

    def do_shutdown(self):
        try:
            self.engine.stop()
        except Exception:
            log.exception('停止引擎失败')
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
    GLib.set_prgname('dev.hpsy.DualSense')
    app = App()
    return app.run(None)


if __name__ == '__main__':
    raise SystemExit(main())
