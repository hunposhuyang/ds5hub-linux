"""Haptic experience page (A): audio-driven experience, measurable knobs,
and clearly labelled synthetic event audition."""
from __future__ import annotations

import time

from gi.repository import Adw, Gtk

from ds5.event_proto import LAYER_VARIANTS, TRANSIENT_VARIANTS
from ds5.runtime_status import RuntimeStatus


def _runtime_status_for(engine):
    getter = getattr(engine, 'runtime_status', None)
    if callable(getter):
        try:
            status = getter()
            if status is not None and callable(
                    getattr(status, 'haptics', None)):
                return status
        except Exception:
            pass
    return RuntimeStatus.from_engine_like(engine)

EVENT_LABELS = {
    'weapon.fire': '武器开火',
    'combat.parry': '格挡/弹反',
    'combat.block': '防御',
    'combat.clash': '兵刃相撞',
    'combat.hit': '击中',
    'motion.footstep': '脚步',
    'motion.swing': '挥动',
    'motion.land': '落地',
    'motion.bow_release': '放箭',
    'ui.tick': '界面提示',
    'impact': '冲击',
}

LAYER_LABELS = {
    'ambience.weather': '天气环境',
    'motion.bow_draw': '拉弓蓄力',
}

# Relative-time demo scripts: (offset_s, kind, payload)
DEMO_SEQUENCES = {
    'fps': {
        'label': 'FPS 爆发',
        'actions': (
            (0.00, 'event', ('weapon.fire', 'rifle', 0.9, 0.0)),
            (0.14, 'event', ('weapon.fire', 'rifle', 0.8, 0.0)),
            (0.28, 'event', ('weapon.fire', 'rifle', 0.85, 0.0)),
            (0.42, 'event', ('weapon.fire', 'smg', 0.7, -0.2)),
            (0.56, 'event', ('weapon.fire', 'smg', 0.7, 0.2)),
            (0.78, 'event', ('combat.hit', 'heavy', 0.9, 0.0)),
            (1.15, 'event', ('impact', 'explosion', 0.8, 0.0)),
        ),
    },
    'rain': {
        'label': '脚步与风雨',
        'actions': (
            (0.00, 'layer_on', ('demo-rain', 'ambience.weather', 'rain', 0.5, 0.0)),
            (0.25, 'event', ('motion.footstep', 'grass', 0.7, -0.25)),
            (0.70, 'event', ('motion.footstep', 'stone', 0.7, 0.25)),
            (1.15, 'event', ('motion.footstep', 'wood', 0.75, -0.2)),
            (1.60, 'event', ('motion.footstep', 'water', 0.7, 0.2)),
            (2.20, 'layer_off', ('demo-rain',)),
            (2.35, 'clear', ()),
        ),
    },
    'melee': {
        'label': '近战对决',
        'actions': (
            (0.00, 'event', ('motion.swing', 'blade', 0.7, -0.2)),
            (0.22, 'event', ('combat.clash', 'steel', 0.85, 0.0)),
            (0.55, 'event', ('combat.parry', 'perfect', 0.8, 0.0)),
            (0.82, 'event', ('combat.hit', 'heavy', 0.9, 0.1)),
        ),
    },
}


def _make_slider_row(title, subtitle, lo, hi, step, value, on_change):
    row = Adw.ActionRow(title=title, subtitle=subtitle)
    row.set_title_lines(0)
    row.set_subtitle_lines(0)
    scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, lo, hi, step)
    scale.set_hexpand(True)
    scale.set_valign(Gtk.Align.CENTER)
    scale.set_size_request(180, -1)
    scale.set_digits(2)
    scale.set_draw_value(True)
    scale.set_value(float(value))
    scale.connect('value-changed', lambda s: on_change(float(s.get_value())))
    row.add_suffix(scale)
    return row


class HapticPage:
    """Controller for the haptic experience page widgets."""

    def __init__(self, window):
        self.window = window
        self.engine = window.engine
        self.config = window.config
        self.page = window._page()
        self._active_layers = {}
        self._layer_switches = {}
        self._sequence = []
        self._sequence_name = None
        self._sequence_clock = 0.0
        self._updating_switches = False
        self._audition_intensity = 0.8
        self._audition_pan = 0.0
        self._event_hits = 0
        self._last_event = None
        self._build()

    # -- page construction -------------------------------------------------
    def _group(self, title, desc=None):
        return self.window._group(self.page, title, desc)

    def _build(self):
        from ui.app import _numeric_row, _switch_row
        g = self._group('触觉总开关与状态')
        g.add(_switch_row(
            '音频与事件触觉（握把）',
            '系统音频与事件触觉总开关；关闭不影响原生振动。',
            self.config, 'haptics_enabled', self.window._apply,
            registry=self.window._switch_registry))
        self.row_state = Adw.ActionRow(title='管线状态', subtitle='-')
        g.add(self.row_state)
        self.row_path = Adw.ActionRow(title='输出路径', subtitle='-')
        g.add(self.row_path)
        self.row_event = Adw.ActionRow(title='事件试听状态', subtitle='-')
        g.add(self.row_event)

        g2 = self._group('声音触觉体验',
                         '播放自己的游戏或音乐；系统声音驱动握把。')
        self.row_hint = Adw.ActionRow(
            title='用真实音频体验',
            subtitle='可用系统音量/游戏声音测试；下方参数实时生效。')
        g2.add(self.row_hint)
        g2.add(_numeric_row(
            '强度增益（×）', '输出增益 0.00–1.50，默认 1.00。',
            self.config, 'haptic_intensity', 0.0, 1.5, 0.05,
            decimals=2, unit='×', on_change=self.window._apply,
            flush_callbacks=self.window._flush_callbacks))
        g2.add(_numeric_row(
            '低频力度（×）', '低频段增益倍率 0.00–2.00，默认 1.00。',
            self.config, 'haptic_low_boost', 0.0, 2.0, 0.05,
            decimals=2, unit='×', on_change=self.window._apply,
            flush_callbacks=self.window._flush_callbacks))
        g2.add(_numeric_row(
            '细节/纹理（×）', '中高频段增益倍率 0.00–2.00，默认 1.00。',
            self.config, 'haptic_detail_boost', 0.0, 2.0, 0.05,
            decimals=2, unit='×', on_change=self.window._apply,
            flush_callbacks=self.window._flush_callbacks))
        self.row_profile = Adw.ActionRow(title='当前触觉参数', subtitle='-')
        g2.add(self.row_profile)

        g3 = self._group(
            '事件试听（合成示意，非真实录音）',
            '用于验证事件协议与输出；不代表真实音效。')
        g3.add(_make_slider_row(
            '试听强度', '0–100%', 0.0, 1.0, 0.05,
            self._audition_intensity, self._set_audition_intensity))
        g3.add(_make_slider_row(
            '试听声像', '左 −1.0 至右 +1.0', -1.0, 1.0, 0.1,
            self._audition_pan, self._set_audition_pan))
        for event, variants in TRANSIENT_VARIANTS.items():
            row = Adw.ActionRow(
                title=EVENT_LABELS.get(event, event),
                subtitle=f'{event} · 合成事件')
            row.set_title_lines(0)
            row.set_subtitle_lines(0)
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            box.set_valign(Gtk.Align.CENTER)
            try:
                dropdown = Gtk.DropDown.new_from_strings(list(variants))
            except Exception:
                dropdown = None
            if dropdown is not None:
                try:
                    dropdown.set_valign(Gtk.Align.CENTER)
                except Exception:
                    pass
                box.append(dropdown)
            button = Gtk.Button(label='试听')
            button.set_valign(Gtk.Align.CENTER)
            button.connect('clicked', self._make_fire_handler(event, dropdown))
            box.append(button)
            row.add_suffix(box)
            g3.add(row)
        for event, variants in LAYER_VARIANTS.items():
            for variant in variants:
                ident = f'layer-{event}-{variant}'
                row = Adw.ActionRow(
                    title=f"{LAYER_LABELS.get(event, event)} · {variant}",
                    subtitle=f'{event} · 持续层（合成示意）')
                row.set_title_lines(0)
                row.set_subtitle_lines(0)
                switch = Gtk.Switch()
                switch.set_valign(Gtk.Align.CENTER)
                switch.set_active(False)
                switch.connect(
                    'notify::active',
                    self._make_layer_handler(ident, event, variant, switch))
                self._layer_switches[ident] = switch
                row.add_suffix(switch)
                row.set_activatable_widget(switch)
                g3.add(row)

        g4 = self._group('演示序列（合成示意）', '一键体验事件组合；可随时停止。')
        demo_row = Adw.ActionRow(title='演示', subtitle='合成事件示例，非真实录音。')
        demo_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        demo_box.set_valign(Gtk.Align.CENTER)
        for key, spec in DEMO_SEQUENCES.items():
            btn = Gtk.Button(label=spec['label'])
            btn.set_valign(Gtk.Align.CENTER)
            btn.connect('clicked', self._make_demo_handler(key))
            demo_box.append(btn)
        stop_btn = Gtk.Button(label='停止全部')
        stop_btn.set_valign(Gtk.Align.CENTER)
        stop_btn.connect('clicked', lambda *_: self.stop_all())
        demo_box.append(stop_btn)
        demo_row.add_suffix(demo_box)
        g4.add(demo_row)

    # -- callbacks ---------------------------------------------------------
    def _set_audition_intensity(self, value):
        self._audition_intensity = max(0.0, min(1.0, float(value)))

    def _set_audition_pan(self, value):
        self._audition_pan = max(-1.0, min(1.0, float(value)))

    def _make_fire_handler(self, event, dropdown):
        def handler(_button):
            variant = 'default'
            if dropdown is not None:
                try:
                    idx = dropdown.get_selected()
                    variants = TRANSIENT_VARIANTS.get(event, ('default',))
                    if 0 <= idx < len(variants):
                        variant = variants[idx]
                except Exception:
                    pass
            self.fire_event(event, variant, self._audition_intensity,
                            self._audition_pan)
        return handler

    def _make_layer_handler(self, ident, event, variant, switch):
        def handler(_switch, _state):
            if self._updating_switches:
                return
            if switch.get_active():
                self._layer_on(ident, event, variant, 0.5, 0.0)
            else:
                self._layer_off(ident)
        return handler

    def _make_demo_handler(self, name):
        return lambda _button: self.start_demo(name)

    # -- studio actions ----------------------------------------------------
    def fire_event(self, event, variant='default', intensity=None, pan=None):
        intensity = self._audition_intensity if intensity is None else intensity
        pan = self._audition_pan if pan is None else pan
        ok = False
        try:
            ok = self.engine.studio_event(
                event, variant=variant, intensity=intensity, pan=pan)
        except Exception:
            ok = False
        self._last_event = f'{event}/{variant}'
        if ok:
            self._event_hits += 1
        else:
            self._last_event += '（事件服务未启动）'
        self._update_event_row()
        return ok

    def _layer_on(self, ident, event, variant, intensity=0.5, pan=0.0):
        now = time.monotonic()
        self._active_layers[ident] = {
            'event': event, 'variant': variant,
            'intensity': float(intensity), 'pan': float(pan),
            'last': now,
        }
        try:
            self.engine.studio_layer(
                ident, event=event, variant=variant,
                intensity=intensity, pan=pan, on=True)
        except Exception:
            pass

    def _layer_off(self, ident):
        self._active_layers.pop(ident, None)
        try:
            self.engine.studio_layer(ident, on=False)
        except Exception:
            pass

    def pause_layer_refresh(self):
        """Stop refreshing layers (called when page is not visible or window closes)."""
        self.stop_all()

    def _refresh_layers(self, force=False):
        now = time.monotonic()
        for ident, layer in list(self._active_layers.items()):
            if not force and now - layer['last'] < 0.5:
                continue
            layer['last'] = now
            try:
                self.engine.studio_layer(
                    ident, event=layer['event'], variant=layer['variant'],
                    intensity=layer['intensity'], pan=layer['pan'], on=True)
            except Exception:
                pass

    def start_demo(self, name):
        spec = DEMO_SEQUENCES.get(name)
        if not spec:
            return False
        self.stop_all()
        now = time.monotonic()
        self._sequence_name = name
        self._sequence_clock = now
        self._sequence = [
            (now + offset, kind, payload)
            for offset, kind, payload in spec['actions']
        ]
        self._sequence.sort(key=lambda item: item[0])
        self._run_sequence_step()
        return True

    def _run_sequence_step(self):
        now = time.monotonic()
        while self._sequence and self._sequence[0][0] <= now:
            _, kind, payload = self._sequence.pop(0)
            if kind == 'event':
                event, variant, intensity, pan = payload
                ok = False
                try:
                    ok = bool(self.engine.studio_event(
                        event, variant=variant, intensity=intensity, pan=pan))
                except Exception:
                    ok = False
                self._last_event = f'{event}/{variant}'
                if ok:
                    self._event_hits += 1
                else:
                    self._last_event += '（事件服务未启动）'
            elif kind == 'layer_on':
                ident, event, variant, intensity, pan = payload
                self._layer_on(ident, event, variant, intensity, pan)
            elif kind == 'layer_off':
                ident = payload[0]
                self._layer_off(ident)
            elif kind == 'clear':
                try:
                    self.engine.studio_clear()
                except Exception:
                    pass
                self._active_layers.clear()
        if not self._sequence and self._sequence_name is not None:
            # Demo finished: clear any temporary demo layers left behind.
            self._sequence_name = None
            if self._active_layers:
                self.stop_all()

    def stop_all(self):
        self._sequence = []
        self._sequence_name = None
        self._active_layers.clear()
        self._updating_switches = True
        try:
            for switch in self._layer_switches.values():
                try:
                    switch.set_active(False)
                except Exception:
                    pass
        finally:
            self._updating_switches = False
        try:
            self.engine.studio_clear()
        except Exception:
            pass
        self._update_event_row()

    # -- status ------------------------------------------------------------
    def _update_event_row(self):
        try:
            self.row_event.set_subtitle(self._clip(
                f'已触发 {self._event_hits} 次 · 最近: '
                f'{self._last_event or "-"}'))
        except Exception:
            pass

    @staticmethod
    def _clip(text, limit=40):
        text = str(text or '')
        return text if len(text) <= limit else text[:limit - 1] + '…'

    def _page_visible(self):
        try:
            get_visible = getattr(self.window, 'get_visible', None)
            if callable(get_visible) and not get_visible():
                return False
            stack = getattr(self.window, '_stack', None)
            if stack is not None:
                return stack.get_visible_child() is self.page
        except Exception:
            return True
        return True

    def refresh(self):
        """Called from MainWindow's 300 ms status timer."""
        try:
            if not self._page_visible():
                if self._active_layers or self._sequence:
                    self.stop_all()
                return
            self._run_sequence_step()
            self._refresh_layers()
            try:
                hs = _runtime_status_for(self.engine).haptics()
            except Exception:
                hs = {}
            mixer = hs.get('mixer') or {}
            state_code = hs.get('state')
            if state_code == 'disabled':
                state = '总开关已关闭'
            elif state_code == 'running':
                state = '触觉管线运行中'
            else:
                state = '触觉管线未就绪/已停止'
            if not hs.get('connected'):
                state = '未连接手柄 · ' + state
            self.row_state.set_subtitle(self._clip(state))
            path_kind = hs.get('path_kind')
            if path_kind == 'virtual_usb':
                path = '蓝牙桥接（虚拟 USB）'
            elif path_kind == 'usb':
                path = 'USB 直连'
            elif path_kind == 'bt':
                path = '蓝牙直连'
            elif path_kind:
                path = str(path_kind)
            else:
                path = '-'
            self.row_path.set_subtitle(self._clip(path))
            port = hs.get('port')
            if port:
                latency = mixer.get('latency_p50_ms')
                lat = f' · 处理延迟 {latency:.2f} ms' if latency is not None else ''
                self.row_event.set_subtitle(
                    self._clip(f'端口 {port} · 事件 {mixer.get("events", 0)} · '
                               f'层 {mixer.get("layers", 0)}{lat}'))
            else:
                err = hs.get('error') or '未启用'
                self.row_event.set_subtitle(self._clip(f'事件服务不可用: {err}'))
            profile = (
                f"预设 {self.config.get('haptic_preset', 'default')} · "
                f"强度 {float(self.config.get('haptic_intensity', 1.0)):.2f}× · "
                f"低频 {float(self.config.get('haptic_low_boost', 1.0)):.2f}× · "
                f"细节 {float(self.config.get('haptic_detail_boost', 1.0)):.2f}×")
            self.row_profile.set_subtitle(self._clip(profile))
        except Exception:
            pass


def build_haptic_page(window):
    controller = HapticPage(window)
    return controller.page, controller
