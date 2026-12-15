"""GTK4 / libadwaita control panel for the DualSense toolkit."""
import threading

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from ds5 import triggers  # noqa: E402
from ds5.config import Config  # noqa: E402
from ds5.engine import Engine  # noqa: E402

GRIP_PROFILES = ('均衡', '细节丰富', '干净', '细腻')
TRIGGER_PROFILES = ('均衡冲击', '载具摩擦')
STYLES = ('标准', '电影', '音乐')
SPEAKER_MODES = ('关闭', '全部游戏声', '特殊事件')
SPEAKER_OUTPUTS = ('扬声器', '耳机')
PRESETS = tuple(triggers.PRESETS.keys())
RANGES = triggers.RANGES


def _scale_row(title, config, key, lo, hi, step, fmt='%.2f'):
    row = Adw.ActionRow(title=title)
    scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, lo, hi, step)
    scale.set_hexpand(True)
    scale.set_valign(Gtk.Align.CENTER)
    scale.set_size_request(240, -1)
    scale.set_digits(0 if step >= 1 else 2)
    scale.set_format_value_func(lambda _s, v, _f=fmt: _f % v)
    scale.set_value(float(config.get(key)))

    def on_change(_s):
        val = _s.get_value()
        config.set(key, int(round(val)) if step >= 1 else val)

    scale.connect('value-changed', on_change)
    row.add_suffix(scale)
    return row


def _switch_row(title, subtitle, config, key, on_change=None):
    row = Adw.SwitchRow(title=title, subtitle=subtitle)
    row.set_active(bool(config.get(key)))

    def handler(_r, _state):
        config.set(key, bool(row.get_active()))
        if on_change:
            on_change()

    row.connect('notify::active', handler)
    return row


def _combo_row(title, config, key, choices, on_change=None):
    row = Adw.ComboRow(title=title, model=Gtk.StringList.new(list(choices)))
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
    def __init__(self, app, config: Config, engine: Engine):
        super().__init__(application=app, title='DualSense')
        self.config = config
        self.engine = engine
        self.set_default_size(900, 720)

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle(title='DualSense', subtitle='Linux 控制面板'))
        toolbar.add_top_bar(header)
        self.set_content(toolbar)

        stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher(stack=stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)
        toolbar.set_content(stack)

        stack.add_titled_with_icon(self._page_overview(), 'overview', '总览', 'audio-speakers-symbolic')
        stack.add_titled_with_icon(self._page_haptics(), 'haptics', '触觉', 'emblem-music-symbolic')
        stack.add_titled_with_icon(self._page_triggers(), 'triggers', '扳机', 'input-gaming-symbolic')
        stack.add_titled_with_icon(self._page_speaker(), 'speaker', '扬声器', 'audio-volume-high-symbolic')
        stack.add_titled_with_icon(self._page_mic(), 'mic', '麦克风', 'audio-input-microphone-symbolic')
        stack.add_titled_with_icon(self._page_input(), 'input', '输入', 'input-mouse-symbolic')

    # ---------- helpers ----------
    def _page(self):
        page = Adw.PreferencesPage()
        return page

    def _group(self, page, title, desc=None):
        group = Adw.PreferencesGroup(title=title, description=desc)
        page.add(group)
        return group

    def _apply(self):
        """Config changed: re-apply live engine settings."""
        eng = self.engine
        if eng.link is None:
            return
        try:
            if eng._engine is not None:
                eng._engine.grip_gain = float(self.config.get('grip_gain'))
                eng._engine.trigger_gain = float(self.config.get('trigger_gain'))
            eng._apply_speaker()
            eng._apply_triggers(force=True)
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
        self.lbl_bridge = Adw.ActionRow(title='蓝牙桥接', subtitle='-')
        g.add(self.lbl_bridge)

        g2 = self._group(page, '开关')
        g2.add(_switch_row('音频触觉', '系统音频实时合成到手柄握把', self.config, 'haptics_enabled', self._apply))
        g2.add(_switch_row('自适应扳机', '按预设输出扳机阻力/震动', self.config, 'triggers_enabled', self._apply))
        g2.add(_switch_row('手柄扬声器', '把系统声音送到手柄喇叭', self.config, 'speaker_enabled', self._apply))
        g2.add(_switch_row('麦克风降噪', '软件降噪并输出虚拟麦克风', self.config, 'mic_denoise', self._apply))
        g2.add(_switch_row('蓝牙自动桥接', '蓝牙手柄自动虚拟成 USB 手柄（虚拟卡/虚拟麦克风）', self.config, 'bridge_auto'))

        g3 = self._group(page, '测试')
        row = Adw.ActionRow(title='触觉测试', subtitle='握把发出低频冲击 / 咔哒声 / 扫频')
        for label, kind in (('冲击', 'thump'), ('咔哒', 'click'), ('扫频', 'sweep')):
            btn = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
            btn.connect('clicked', self._on_test, kind)
            row.add_suffix(btn)
        g3.add(row)

        row2 = Adw.ActionRow(title='扳机测试', subtitle='把当前左右扳机预设重新下发（强制）')
        btn2 = Gtk.Button(label='重新下发', valign=Gtk.Align.CENTER)
        btn2.connect('clicked', lambda *_: self._apply())
        row2.add_suffix(btn2)
        g3.add(row2)

        GLib.timeout_add(300, self._update_status)
        return page

    def _on_test(self, _btn, kind):
        try:
            self.engine.test_haptics(kind)
        except Exception as exc:
            self._toast(f'测试失败：{exc}')

    def _toast(self, text):
        root = self.get_root()
        toast = Adw.Toast.new(text)
        toast.set_timeout(3)
        try:
            root.get_toast_overlay().add_toast(toast)
        except Exception:
            pass

    def _update_status(self):
        st = self.engine.status
        if self.engine.link is not None:
            dev = self.engine.link.dev
            kind = '蓝牙(虚拟USB)' if dev.virtual else dev.bus.upper()
            self.lbl_dev.set_subtitle(f'{kind} · {dev.path} · {dev.product:04x}')
        else:
            self.lbl_dev.set_subtitle('未连接')
        bat = st.get('battery')
        self.lbl_batt.set_subtitle(f'{bat}%' if bat is not None else '-')
        parts = []
        parts.append('音频输出: ' + ('可用' if st.get('audio') else '不可用'))
        parts.append('触觉引擎: ' + ('运行' if st.get('haptics') else '停止'))
        parts.append('降噪: ' + ('运行' if st.get('mic') else '停止'))
        if st.get('error'):
            parts.append('错误: ' + str(st['error'])[:80])
        self.lbl_audio.set_subtitle(' · '.join(parts))
        br = st.get('bridge')
        if br == 'running':
            b = self.engine._bridge
            extra = ''
            if b is not None and b.backend is not None:
                extra = f" · mic {b.backend.mic_packets} 包 / {b.backend.mic_enabled and '开' or '关'}"
            self.lbl_bridge.set_subtitle('运行中（虚拟 USB）' + extra)
        elif br == 'usb':
            self.lbl_bridge.set_subtitle('USB 直连，无需桥接')
        elif br == 'error':
            self.lbl_bridge.set_subtitle('错误: ' + str(st.get('bridge_error'))[:90])
        else:
            self.lbl_bridge.set_subtitle('关闭')
        try:
            raise StopIteration
        except StopIteration:
            pass
        # keep timeout alive
        return True

    def _page_haptics(self):
        page = self._page()
        g = self._group(page, '风格', '决定音频如何变成握把震动')
        g.add(_combo_row('场景风格', self.config, 'haptic_style', STYLES, self._apply))
        g.add(_combo_row('握把配置', self.config, 'grip_profile', GRIP_PROFILES, self._apply))
        g.add(_combo_row('扳机配置', self.config, 'trigger_profile', TRIGGER_PROFILES, self._apply))
        g2 = self._group(page, '强度')
        g2.add(_scale_row('握把总强度', self.config, 'grip_gain', 0.0, 3.0, 0.05))
        g2.add(_scale_row('扳机总强度', self.config, 'trigger_gain', 0.0, 3.0, 0.05))
        g2.add(_scale_row('左握把', self.config, 'grip_left_gain', 0.0, 2.0, 0.05))
        g2.add(_scale_row('右握把', self.config, 'grip_right_gain', 0.0, 2.0, 0.05))
        g2.add(_scale_row('左扳机', self.config, 'trigger_left_gain', 0.0, 2.0, 0.05))
        g2.add(_scale_row('右扳机', self.config, 'trigger_right_gain', 0.0, 2.0, 0.05))
        g3 = self._group(page, '处理')
        g3.add(_switch_row('左右握把对调', None, self.config, 'swap_grips', self._apply))
        g3.add(_switch_row('语音门控', '纯对话时不让握把震动', self.config, 'voice_gate', self._apply))
        g3.add(_switch_row('扳机按压时抑制握把', '按住扳机时握把退到 30%', self.config, 'trigger_press_gate', self._apply))
        return page

    def _page_triggers(self):
        page = self._page()
        for side, label in (('L', '左扳机 L2'), ('R', '右扳机 R2')):
            g = self._group(page, label)
            g.add(_combo_row('手感预设', self.config, f'trig_preset_{side}', PRESETS, self._apply))
            for pname, lo, hi, label2 in (('start', RANGES['start'][0], RANGES['start'][1], '起始位置 %'),
                                          ('strength', RANGES['strength'][0], RANGES['strength'][1], '强度'),
                                          ('end', RANGES['end'][0], RANGES['end'][1], '结束位置 %'),
                                          ('freq', RANGES['freq'][0], RANGES['freq'][1], '震动频率 Hz')):
                g.add(_scale_row(label2, self.config, triggers.key(pname, side), lo, hi, 1, fmt='%d'))
        return page

    def _page_speaker(self):
        page = self._page()
        g = self._group(
            page, '手柄扬声器',
            '系统输出设备选「DualSense」时手柄喇叭出声；选其他输出设备时手柄喇叭静音（握把触觉照常）。'
            '“全部游戏声”是额外把系统默认输出镜像到手柄喇叭，一般不需要开。')
        g.add(_switch_row('启用硬件输出', None, self.config, 'speaker_enabled', self._apply))
        g.add(_combo_row('镜像模式', self.config, 'speaker_mode', SPEAKER_MODES, self._apply))
        g.add(_combo_row('输出', self.config, 'speaker_output', SPEAKER_OUTPUTS, self._apply))
        g.add(_scale_row('音量', self.config, 'speaker_volume', 0, 100, 1, fmt='%d'))
        g.add(_scale_row('前置增益 preamp', self.config, 'speaker_preamp', 0, 7, 1, fmt='%d'))
        return page

    def _page_mic(self):
        page = self._page()
        g = self._group(page, '麦克风', '虚拟源 ds5-mic-dn.monitor')
        g.add(_switch_row('降噪', None, self.config, 'mic_denoise', self._apply))
        g.add(_scale_row('降噪强度', self.config, 'mic_denoise_strength', 0.0, 1.0, 0.05))
        g.add(_scale_row('静音阈值 dBFS（-80 关闭噪声门）', self.config, 'mic_gate_threshold_db', -80.0, -10.0, 1.0, fmt='%d'))
        g.add(_scale_row('增益', self.config, 'mic_gain', 0.0, 4.0, 0.05))
        return page

    def _page_input(self):
        page = self._page()
        g = self._group(page, '摇杆死区', '百分比，100 = 内核默认')
        g.add(_scale_row('左摇杆', self.config, 'stick_dz_L', 0, 200, 1, fmt='%d'))
        g.add(_scale_row('右摇杆', self.config, 'stick_dz_R', 0, 200, 1, fmt='%d'))
        g2 = self._group(page, '其他')
        g2.add(_switch_row('触摸板', None, self.config, 'touchpad_enabled'))
        g2.add(_switch_row('震动马达', None, self.config, 'rumble_enabled'))
        return page


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id='dev.hpsy.DualSense')
        self.config = Config()
        self.engine = Engine(self.config)
        self.win = None

    def do_activate(self):
        if self.win is None:
            self.win = MainWindow(self, self.config, self.engine)
        self.win.present()
        self.engine.start()

    def do_shutdown(self):
        self.engine.stop()
        Adw.Application.do_shutdown(self)


def main():
    app = App()
    return app.run(None)


if __name__ == '__main__':
    raise SystemExit(main())
