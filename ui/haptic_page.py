"""Haptic experience page (A): audio-driven experience, measurable knobs,
and clearly labelled synthetic event audition."""
from __future__ import annotations

import time

from gi.repository import Adw, Gtk

from ds5.haptic_catalog import (
    DEFAULT_CATALOG,
    LAYER_KIND,
    LAYER_VARIANTS,
    TRANSIENT_KIND,
    TRANSIENT_VARIANTS,
)
from ds5.runtime_status import RuntimeStatus
from ui.haptic_metadata import DEMO_SEQUENCES, EVENT_LABELS, LAYER_LABELS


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

# EVENT_LABELS / LAYER_LABELS / DEMO_SEQUENCES are imported from the GTK-free
# metadata module and re-exported here for backwards compatibility.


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
        self._waveform_group = None
        self.row_waveform = None
        self._waveform_row = None
        self.waveform_dropdown = None
        self.waveform_play_button = None
        self.waveform_stop_button = None
        self._waveform_built = False
        self._waveform_enabled = False
        self._waveform_assets = []
        self._waveform_asset_ids = []
        self._waveform_asset_count = 0
        self._waveform_error = None
        self._waveform_last_play_id = None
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
        self._waveform_group = g2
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
        for spec in DEFAULT_CATALOG.all_specs():
            if spec.kind != TRANSIENT_KIND:
                continue
            event = spec.name
            variants = spec.variants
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
            button.connect(
                'clicked',
                self._make_fire_handler(event, dropdown, variants))
            box.append(button)
            row.add_suffix(box)
            g3.add(row)
        for spec in DEFAULT_CATALOG.all_specs():
            if spec.kind != LAYER_KIND:
                continue
            event = spec.name
            for variant in spec.variants:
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
        self._refresh_waveform()

    # -- waveform asset audition (inside the second group) ----------------
    def _ensure_waveform_row(self):
        if getattr(self, '_waveform_built', False):
            return
        group = getattr(self, '_waveform_group', None)
        if group is None:
            return
        row = Adw.ActionRow(title='素材试听', subtitle='素材未加载')
        row.set_title_lines(0)
        row.set_subtitle_lines(0)
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        box.set_valign(Gtk.Align.CENTER)
        try:
            dropdown = Gtk.DropDown.new_from_strings(
                list(getattr(self, '_waveform_asset_ids', [])))
        except Exception:
            dropdown = None
        if dropdown is not None:
            try:
                dropdown.set_valign(Gtk.Align.CENTER)
            except Exception:
                pass
            box.append(dropdown)
        play_btn = Gtk.Button(label='播放')
        play_btn.set_valign(Gtk.Align.CENTER)
        play_btn.connect('clicked', self._on_waveform_play)
        box.append(play_btn)
        stop_btn = Gtk.Button(label='停止')
        stop_btn.set_valign(Gtk.Align.CENTER)
        stop_btn.connect('clicked', self._on_waveform_stop)
        box.append(stop_btn)
        row.add_suffix(box)
        try:
            row.set_visible(False)
        except Exception:
            pass
        group.add(row)
        self.row_waveform = row
        self._waveform_row = row
        self.waveform_dropdown = dropdown
        self.waveform_play_button = play_btn
        self.waveform_stop_button = stop_btn
        self._waveform_built = True

    def _set_waveform_choices(self, ids):
        self._waveform_asset_ids = list(ids)
        dropdown = getattr(self, 'waveform_dropdown', None)
        if dropdown is None:
            return
        try:
            string_list = getattr(Gtk, 'StringList', None)
            set_model = getattr(dropdown, 'set_model', None)
            if string_list is not None and callable(set_model):
                if hasattr(string_list, 'new'):
                    model = string_list.new(list(ids))
                else:
                    model = string_list(list(ids))
                set_model(model)
                try:
                    dropdown.set_selected(0)
                except Exception:
                    pass
                return
        except Exception:
            pass
        # Fallback for minimal test widgets exposing a plain strings list.
        if hasattr(dropdown, 'strings'):
            try:
                dropdown.strings = list(ids)
                if hasattr(dropdown, 'selected'):
                    dropdown.selected = 0
            except Exception:
                pass

    def _set_waveform_status_text(self, text):
        row = getattr(self, 'row_waveform', None)
        if row is None:
            return
        try:
            row.set_subtitle(self._clip(text, 64))
        except Exception:
            pass

    def _refresh_waveform(self):
        engine = getattr(self, 'engine', None)
        status_fn = getattr(engine, 'waveform_status', None)
        if not callable(status_fn):
            row = getattr(self, 'row_waveform', None)
            if row is not None:
                try:
                    row.set_visible(False)
                except Exception:
                    pass
            return
        try:
            status = status_fn()
        except Exception:
            status = {}
        if not isinstance(status, dict):
            status = {}
        enabled = bool(status.get('enabled'))
        self._waveform_enabled = enabled
        if not enabled:
            row = getattr(self, 'row_waveform', None)
            if row is not None:
                try:
                    row.set_visible(False)
                except Exception:
                    pass
            return
        try:
            self._waveform_asset_count = int(
                status.get('asset_count', 0) or 0)
        except (TypeError, ValueError, OverflowError):
            self._waveform_asset_count = 0
        assets = []
        list_error = None
        list_fn = getattr(engine, 'waveform_list_assets', None)
        if callable(list_fn):
            try:
                res = list_fn()
            except Exception:
                res = None
                list_error = 'waveform_list_assets_failed'
            if isinstance(res, dict):
                if res.get('ok'):
                    raw_assets = res.get('assets')
                    if isinstance(raw_assets, list):
                        assets = raw_assets
                else:
                    list_error = str(res.get('error') or 'asset_list_error')
        ids = []
        for item in assets:
            if (isinstance(item, dict)
                    and isinstance(item.get('id'), str)
                    and item['id']):
                ids.append(item['id'])
        self._waveform_assets = assets
        self._ensure_waveform_row()
        self._set_waveform_choices(ids)
        row = getattr(self, 'row_waveform', None)
        if row is not None:
            try:
                row.set_visible(True)
            except Exception:
                pass
        play_btn = getattr(self, 'waveform_play_button', None)
        if play_btn is not None:
            try:
                play_btn.set_sensitive(bool(ids))
            except Exception:
                pass
        stop_btn = getattr(self, 'waveform_stop_button', None)
        if stop_btn is not None:
            try:
                stop_btn.set_sensitive(True)
            except Exception:
                pass
        if list_error:
            self._set_waveform_status_text(f'素材列表错误: {list_error}')
        elif self._waveform_error:
            self._set_waveform_status_text(self._waveform_error)
        else:
            player = status.get('player')
            playing = (player.get('playing', 0)
                       if isinstance(player, dict) else 0)
            text = f'素材 {len(ids)} 个'
            if status.get('library_error'):
                text += f' · 素材库错误: {status.get("library_error")}'
            elif status.get('assets_ok'):
                text += f' · 播放中 {playing}'
            self._set_waveform_status_text(text)

    def _on_waveform_play(self, _button=None):
        ids = list(getattr(self, '_waveform_asset_ids', []))
        dropdown = getattr(self, 'waveform_dropdown', None)
        index = 0
        if dropdown is not None:
            try:
                index = int(dropdown.get_selected())
            except Exception:
                index = 0
        if not ids or index < 0 or index >= len(ids):
            self._waveform_error = '未选择素材'
            self._set_waveform_status_text(self._waveform_error)
            return None
        asset_id = ids[index]
        play_fn = getattr(self.engine, 'waveform_play', None)
        if not callable(play_fn):
            self._waveform_error = '播放失败: asset_disabled'
            self._set_waveform_status_text(self._waveform_error)
            return None
        try:
            result = play_fn(asset_id)
        except Exception:
            result = None
        if isinstance(result, dict) and result.get('ok'):
            play_id = result.get('play_id')
            self._waveform_last_play_id = play_id
            self._waveform_error = None
            self._set_waveform_status_text(
                f'播放中: {asset_id} (id={play_id})')
        else:
            code = 'waveform_play_failed'
            message = ''
            if isinstance(result, dict):
                code = result.get('error') or code
                message = result.get('message') or ''
            text = f'播放失败: {code}'
            if message:
                text += f' {message}'
            self._waveform_error = text
            self._set_waveform_status_text(text)
        return result

    def _on_waveform_stop(self, _button=None):
        stop_fn = getattr(self.engine, 'waveform_stop_all', None)
        if not callable(stop_fn):
            self._waveform_error = '停止失败: asset_disabled'
            self._set_waveform_status_text(self._waveform_error)
            return None
        try:
            result = stop_fn()
        except Exception:
            result = None
        if isinstance(result, dict) and result.get('ok'):
            self._waveform_error = None
            self._set_waveform_status_text('已停止')
        else:
            code = 'waveform_stop_failed'
            if isinstance(result, dict):
                code = result.get('error') or code
            self._waveform_error = f'停止失败: {code}'
            self._set_waveform_status_text(self._waveform_error)
        return result

    # -- callbacks ---------------------------------------------------------
    def _set_audition_intensity(self, value):
        self._audition_intensity = max(0.0, min(1.0, float(value)))

    def _set_audition_pan(self, value):
        self._audition_pan = max(-1.0, min(1.0, float(value)))

    def _make_fire_handler(self, event, dropdown, variants=None):
        if variants is None:
            try:
                variants = DEFAULT_CATALOG.variants(TRANSIENT_KIND, event)
            except Exception:
                variants = ('default',)
        variants = tuple(variants)

        def handler(_button):
            variant = 'default'
            if dropdown is not None:
                try:
                    idx = dropdown.get_selected()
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
            self._refresh_waveform()
        except Exception:
            pass


def build_haptic_page(window):
    controller = HapticPage(window)
    return controller.page, controller
