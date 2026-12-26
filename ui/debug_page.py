"""DS5 debug centre page (B): live input tester, read-only output decode,
link telemetry, raw report capture / diagnostics export."""
from __future__ import annotations

import secrets
import threading
import time
from datetime import datetime
from pathlib import Path

from gi.repository import Adw, GLib, Gtk

from ds5.runtime_status import RuntimeStatus


def _runtime_status_for(engine):
    getter = getattr(engine, 'runtime_status', None)
    if callable(getter):
        try:
            status = getter()
            if (status is not None
                    and callable(getattr(status, 'live', None))
                    and callable(getattr(status, 'debug', None))):
                return status
        except Exception:
            pass
    return RuntimeStatus.from_engine_like(engine)

BUTTON_NAMES = (
    ('square', '□'), ('cross', '×'), ('circle', '○'), ('triangle', '△'),
    ('l1', 'L1'), ('r1', 'R1'), ('l2', 'L2'), ('r2', 'R2'),
    ('create', 'Create'), ('options', 'Options'), ('l3', 'L3'), ('r3', 'R3'),
    ('ps', 'PS'), ('touchpad', 'Pad'), ('mute', 'Mute'),
    ('fn1', 'Fn1'), ('fn2', 'Fn2'),
    ('paddle_left', '背左'), ('paddle_right', '背右'),
)
DPAD_NAMES = ('上', '右上', '右', '右下', '下', '左下', '左', '左上')


def _clip(text, limit=40):
    text = str(text or '')
    return text if len(text) <= limit else text[:limit - 1] + '…'


def _fmt_rate(value):
    try:
        return f'{float(value):.1f}'
    except (TypeError, ValueError):
        return '-'


class DebugPage:
    TICK_MS = 50
    TELEMETRY_EVERY = 0.5

    def __init__(self, window):
        self.window = window
        self.engine = window.engine
        self.page = window._page()
        self._last_snapshot = None
        self._last_telem = 0.0
        self._export_busy = False
        self._export_msg = ''
        self._timer_id = None
        self._build()
        try:
            self._timer_id = GLib.timeout_add(self.TICK_MS, self._tick)
        except Exception:
            self._timer_id = None

    # -- page construction -------------------------------------------------
    def _group(self, title, desc=None):
        return self.window._group(self.page, title, desc)

    def _build(self):
        g = self._group('实时输入', '每 50 ms 刷新；连接手柄后自动显示。')
        self.row_conn = Adw.ActionRow(title='连接', subtitle='等待手柄输入…')
        g.add(self.row_conn)
        self.row_sticks = Adw.ActionRow(title='摇杆读数', subtitle='-')
        g.add(self.row_sticks)
        self.row_triggers = Adw.ActionRow(title='扳机 L2 / R2', subtitle='-')
        g.add(self.row_triggers)
        self.row_buttons = Adw.ActionRow(title='按键', subtitle='-')
        g.add(self.row_buttons)
        self.row_dpad = Adw.ActionRow(title='十字键', subtitle='-')
        g.add(self.row_dpad)
        self.row_touch = Adw.ActionRow(title='触摸板', subtitle='-')
        g.add(self.row_touch)
        self.row_sensors = Adw.ActionRow(title='陀螺仪 / 加速度计', subtitle='-')
        g.add(self.row_sensors)
        self.row_battery = Adw.ActionRow(title='电量 / 状态', subtitle='-')
        g.add(self.row_battery)
        self.row_input_rate = Adw.ActionRow(title='输入速率', subtitle='-')
        g.add(self.row_input_rate)

        g2 = self._group('输出状态（只读解码）', '最近一次下发的输出块。')
        self.row_out_led = Adw.ActionRow(title='灯条 / 指示灯', subtitle='-')
        g2.add(self.row_out_led)
        self.row_out_audio = Adw.ActionRow(title='音量 / 音频控制', subtitle='-')
        g2.add(self.row_out_audio)
        self.row_out_trigger = Adw.ActionRow(title='扳机效果（只读）', subtitle='-')
        g2.add(self.row_out_trigger)
        self.row_out_flags = Adw.ActionRow(title='有效标志 / 来源', subtitle='-')
        g2.add(self.row_out_flags)

        g3 = self._group('链路与性能遥测', '约每 0.5 秒刷新。')
        self.row_device = Adw.ActionRow(title='设备 / 桥接', subtitle='-')
        g3.add(self.row_device)
        self.row_stream = Adw.ActionRow(title='蓝牙流模式 / 报文', subtitle='-')
        g3.add(self.row_stream)
        self.row_rate = Adw.ActionRow(title='输出速率', subtitle='-')
        g3.add(self.row_rate)
        self.row_errors = Adw.ActionRow(title='错误 / 回退', subtitle='-')
        g3.add(self.row_errors)
        self.row_audio = Adw.ActionRow(title='音频 / 麦克风', subtitle='-')
        g3.add(self.row_audio)
        self.row_events = Adw.ActionRow(title='事件服务 / 触觉', subtitle='-')
        g3.add(self.row_events)
        self.row_latency = Adw.ActionRow(title='触觉处理延迟', subtitle='-')
        g3.add(self.row_latency)

        g4 = self._group('原始报告录制与诊断包', '默认录制 10 秒；仅本地保存。')
        self.row_capture = Adw.ActionRow(title='报告录制', subtitle='未在录制')
        g4.add(self.row_capture)
        cap_row = Adw.ActionRow(title='操作', subtitle='开始/停止录制，或重置统计。')
        cap_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        cap_box.set_valign(Gtk.Align.CENTER)
        self.btn_cap_start = Gtk.Button(label='开始录制')
        self.btn_cap_start.connect('clicked', self._on_start_capture)
        self.btn_cap_stop = Gtk.Button(label='停止')
        self.btn_cap_stop.connect('clicked', self._on_stop_capture)
        self.btn_cap_reset = Gtk.Button(label='重置统计')
        self.btn_cap_reset.connect('clicked', self._on_reset_stats)
        cap_box.append(self.btn_cap_start)
        cap_box.append(self.btn_cap_stop)
        cap_box.append(self.btn_cap_reset)
        cap_row.add_suffix(cap_box)
        g4.add(cap_row)
        self.row_export = Adw.ActionRow(
            title='诊断包', subtitle='导出 zip（快照/诊断/脱敏；可选原始报告）。')
        export_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        export_box.set_valign(Gtk.Align.CENTER)
        try:
            self.chk_include_reports = Gtk.CheckButton.new_with_label(
                '含原始报告（敏感）')
            self.chk_include_reports.set_active(False)
            export_box.append(self.chk_include_reports)
        except Exception:
            self.chk_include_reports = None
        self.btn_export = Gtk.Button(label='导出诊断包')
        self.btn_export.set_valign(Gtk.Align.CENTER)
        self.btn_export.connect('clicked', self._on_export_bundle)
        export_box.append(self.btn_export)
        self.row_export.add_suffix(export_box)
        g4.add(self.row_export)

    # -- periodic tick -----------------------------------------------------
    def _visible(self):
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

    def _tick(self):
        try:
            if not self._visible():
                return True
            view = _runtime_status_for(self.engine)
            live = view.live()
            self._last_snapshot = live
            self._update_live(live)
            now = time.monotonic()
            if now - self._last_telem >= self.TELEMETRY_EVERY:
                self._last_telem = now
                snap = view.debug()
                merged = dict(snap)
                merged['input'] = live.get('input')
                merged['counters'] = live.get('counters')
                merged['rates'] = live.get('rates')
                merged['capture'] = live.get('capture')
                merged['time'] = live.get('time')
                dev = dict(snap.get('device') or {})
                live_dev = live.get('device') or {}
                if live_dev.get('battery') is not None \
                        and dev.get('battery') is None:
                    dev['battery'] = live_dev.get('battery')
                if 'connected' in live_dev:
                    dev['connected'] = live_dev.get('connected')
                merged['device'] = dev
                self._last_snapshot = merged
                self._update_telemetry(snap)
            self._update_capture(live)
            if self._export_msg:
                try:
                    self.row_export.set_subtitle(_clip(self._export_msg))
                except Exception:
                    pass
                self._export_msg = ''
        except Exception:
            pass
        return True

    def stop_timer(self):
        if self._timer_id is not None:
            try:
                GLib.source_remove(self._timer_id)
            except Exception:
                pass
            self._timer_id = None

    def _update_live(self, snap):
        inp = snap.get('input')
        dev = snap.get('device') or {}
        if not inp or not dev.get('connected', True):
            self.row_conn.set_subtitle('等待手柄输入…')
            self.row_sticks.set_subtitle('-')
            return
        bus = inp.get('bus') or '-'
        connected = '已连接'
        try:
            self.row_conn.set_subtitle(_clip(
                f'{connected} · {bus} · 包 #{snap.get("counters", {}).get("in_packets", 0)}'))
        except Exception:
            pass
        sticks = inp.get('sticks') or {}
        norm = inp.get('sticks_norm') or {}
        try:
            lx, ly = norm.get('lx', 0.0), norm.get('ly', 0.0)
            rx, ry = norm.get('rx', 0.0), norm.get('ry', 0.0)
            self.row_sticks.set_subtitle(_clip(
                f'L {lx:+.2f},{ly:+.2f} (raw {sticks.get("lx")},{sticks.get("ly")})'
                f' · R {rx:+.2f},{ry:+.2f} (raw {sticks.get("rx")},{sticks.get("ry")})',
                72))
        except Exception:
            pass
        try:
            l2, r2 = inp.get('l2', 0), inp.get('r2', 0)
            self.row_triggers.set_subtitle(
                _clip(f'L2 {int(l2)} ({int(l2) / 255.0:.2f}) · '
                      f'R2 {int(r2)} ({int(r2) / 255.0:.2f})'))
        except Exception:
            pass
        try:
            buttons = inp.get('buttons') or {}
            parts = []
            for name, glyph in BUTTON_NAMES:
                if name not in buttons:
                    continue
                if buttons.get(name):
                    parts.append(f'●{glyph}')
            self.row_buttons.set_subtitle(_clip(
                ' '.join(parts) if parts else '（无按键按下）'))
        except Exception:
            pass
        try:
            dpad = inp.get('dpad')
            self.row_dpad.set_subtitle(
                DPAD_NAMES[dpad] if isinstance(dpad, int) and 0 <= dpad < 8 else '居中')
        except Exception:
            pass
        try:
            pts = inp.get('touchpad') or []
            texts = []
            for idx, p in enumerate(pts, 1):
                if p.get('active'):
                    texts.append(f'{idx}: x={p.get("x")} y={p.get("y")} id={p.get("id")}')
                else:
                    texts.append(f'{idx}: -')
            self.row_touch.set_subtitle(_clip(' · '.join(texts) or '-'))
        except Exception:
            pass
        try:
            gyro = inp.get('gyro') or (0, 0, 0)
            accel = inp.get('accel') or (0, 0, 0)
            self.row_sensors.set_subtitle(_clip(
                f'G {gyro[0]},{gyro[1]},{gyro[2]} · '
                f'A {accel[0]},{accel[1]},{accel[2]}'))
        except Exception:
            pass
        try:
            extras = []
            if inp.get('headphone'):
                extras.append('耳机')
            if inp.get('mic_detected'):
                extras.append('麦克风')
            if inp.get('mute'):
                extras.append('静音')
            bat = inp.get('battery')
            bat_text = f'{bat}%' if bat is not None else '-'
            if extras:
                bat_text += ' · ' + '/'.join(extras)
            if dev.get('battery') is not None and bat is None:
                bat_text = f"{dev.get('battery')}%"
            self.row_battery.set_subtitle(_clip(bat_text))
        except Exception:
            pass
        rates = snap.get('rates') or {}
        try:
            self.row_input_rate.set_subtitle(_clip(
                f'{_fmt_rate(rates.get("in_packets_per_s"))} 包/s · '
                f'{rates.get("in_bytes_per_s", 0)} B/s'))
        except Exception:
            pass

    def _update_telemetry(self, snap):
        dev = snap.get('device') or {}
        bridge = snap.get('bridge') or {}
        audio = snap.get('audio') or {}
        events = snap.get('events') or {}
        counters = snap.get('counters') or {}
        rates = snap.get('rates') or {}
        output = snap.get('output') or {}
        try:
            self.row_device.set_subtitle(_clip(
                f"{(dev.get('name') or '未连接')} · {dev.get('bus') or '-'}"
                f" · 虚拟={dev.get('virtual')} · 桥接={dev.get('bridge') or '-'}"))
        except Exception:
            pass
        try:
            mode = bridge.get('stream_mode')
            self.row_stream.set_subtitle(_clip(
                f"模式={mode or '-'} · full={bridge.get('packets_full', 0)}"
                f" · haptics={bridge.get('packets_haptics_only', 0)}"
                f" · rx={bridge.get('rx_bt', 0)}"))
        except Exception:
            pass
        try:
            self.row_rate.set_subtitle(_clip(
                f"出 {_fmt_rate(rates.get('out_packets_per_s'))} 包/s · "
                f"{rates.get('out_bytes_per_s', 0)} B/s · 累计 "
                f"{counters.get('out_packets', 0)} 包"))
        except Exception:
            pass
        try:
            self.row_errors.set_subtitle(_clip(
                f"回退={bridge.get('fallbacks', 0)} · 写错={bridge.get('write_errors', 0)}"
                f" · 流错={bridge.get('stream_errors', 0)}"
                f" · 输入错={counters.get('in_errors', 0)}"))
        except Exception:
            pass
        try:
            monitor = '可用' if audio.get('monitor') else '不可用'
            if audio.get('monitor_error'):
                monitor += f"({audio.get('monitor_error')})"
            mic_val = audio.get('mic_level')
            self.row_audio.set_subtitle(_clip(
                f"监听 {monitor} · 后端 {audio.get('backend') or '-'}"
                + (f" · 麦克风 {float(mic_val):.3f}" if isinstance(mic_val, (int, float)) else '')))
        except Exception:
            pass
        try:
            self.row_events.set_subtitle(_clip(
                f"端口 {events.get('port') or '-'} · 会话 "
                f"{(events.get('server') or {}).get('clients', 0)} · 事件 "
                f"{events.get('events', 0)} · 丢弃 {events.get('dropped', 0)}"))
        except Exception:
            pass
        try:
            p50 = events.get('latency_p50_ms')
            p95 = events.get('latency_p95_ms')
            if p50 is None:
                text = '暂无事件样本'
            else:
                text = f'p50 {p50:.2f} ms · p95 {p95:.2f} ms'
            if not (snap.get('haptics') or {}).get('enabled', True):
                text += ' · 总开关关闭'
            self.row_latency.set_subtitle(_clip(text))
        except Exception:
            pass
        common = output.get('common') if output else None
        try:
            if common:
                rgb = common.get('lightbar_rgb', (0, 0, 0))
                self.row_out_led.set_subtitle(_clip(
                    f"灯条 RGB {rgb} · 亮度 {common.get('led_brightness')}"
                    f" · 玩家灯 {common.get('player_leds')}"
                    f" · 静音灯 {common.get('mute_button_led')}"))
            else:
                self.row_out_led.set_subtitle('无输出数据')
        except Exception:
            pass
        try:
            if common:
                self.row_out_audio.set_subtitle(_clip(
                    f"喇叭 {common.get('speaker_volume')} · 耳机 "
                    f"{common.get('headphone_volume')} · 麦克风 "
                    f"{common.get('mic_volume')} · audio {common.get('audio_control')}"))
            else:
                self.row_out_audio.set_subtitle('无输出数据')
        except Exception:
            pass
        try:
            if common:
                left = common.get('left_trigger_effect') or ''
                right = common.get('right_trigger_effect') or ''
                self.row_out_trigger.set_subtitle(_clip(
                    f'L {left[:11]}… · R {right[:11]}…'))
            else:
                self.row_out_trigger.set_subtitle('无输出数据')
        except Exception:
            pass
        try:
            if common:
                self.row_out_flags.set_subtitle(_clip(
                    f"v0=0x{common.get('valid_flag0', 0):02x} "
                    f"v1=0x{common.get('valid_flag1', 0):02x} "
                    f"v2=0x{common.get('valid_flag2', 0):02x}"
                    f" · 来源 {output.get('source') or '-'}"))
            elif output:
                self.row_out_flags.set_subtitle(_clip(
                    f"id=0x{(output.get('id') or 0):02x} len={output.get('len')}"
                    f" · 来源 {output.get('source') or '-'}"))
            else:
                self.row_out_flags.set_subtitle('无输出数据')
        except Exception:
            pass

    def _update_capture(self, snap):
        cap = snap.get('capture') or {}
        try:
            if cap.get('available'):
                if cap.get('recording'):
                    text = (f"录制中 · 已录 {cap.get('count', 0)} 条 · "
                            f"剩余 {cap.get('remaining', 0):.1f} s")
                else:
                    text = (f"已停止 · {cap.get('count', 0)} 条 / "
                            f"{cap.get('bytes', 0)} B"
                            + (f" · 丢弃 {cap.get('dropped')}" if cap.get('dropped') else ''))
                self.row_capture.set_subtitle(_clip(text))
            else:
                self.row_capture.set_subtitle('未录制')
            self.btn_cap_start.set_sensitive(not cap.get('recording', False))
            self.btn_cap_stop.set_sensitive(bool(cap.get('recording')))
            self.btn_export.set_sensitive(
                not self._export_busy
                and (cap.get('available') or True))
        except Exception:
            pass

    # -- actions -----------------------------------------------------------
    def _on_start_capture(self, *_args):
        try:
            self.engine.start_capture(10.0)
        except Exception as exc:
            self._export_msg = f'开始录制失败: {exc}'

    def _on_stop_capture(self, *_args):
        try:
            self.engine.stop_capture()
        except Exception as exc:
            self._export_msg = f'停止录制失败: {exc}'

    def _on_reset_stats(self, *_args):
        try:
            self.engine.reset_debug_stats()
        except Exception as exc:
            self._export_msg = f'重置失败: {exc}'

    def _on_export_bundle(self, *_args):
        if self._export_busy:
            return
        self._export_busy = True
        try:
            self.btn_export.set_sensitive(False)
        except Exception:
            pass
        home = Path.home()
        base = home / 'Downloads'
        if not base.exists():
            base = home / '.cache' / 'ds5hub-linux'
        try:
            base.mkdir(parents=True, exist_ok=True)
        except OSError:
            base = home
        path = base / (
            f'ds5hub-debug-{datetime.now().strftime("%Y%m%d-%H%M%S")}-'
            f'{secrets.token_hex(3)}.zip')
        include_reports = bool(
            self.chk_include_reports is not None
            and self.chk_include_reports.get_active())

        def worker():
            msg = ''
            try:
                self.engine.export_diagnostics_bundle(
                    str(path), include_reports=include_reports)
                msg = f'已导出: {path}'
            except Exception as exc:
                msg = f'导出失败: {exc}'
            def done():
                self._export_busy = False
                self._export_msg = msg
                try:
                    self.btn_export.set_sensitive(True)
                    self.row_export.set_subtitle(_clip(msg))
                except Exception:
                    pass
                return False
            try:
                GLib.idle_add(done)
            except Exception:
                pass
        try:
            threading.Thread(target=worker, daemon=True).start()
        except Exception as exc:
            self._export_busy = False
            self._export_msg = f'导出失败: {exc}'


def build_debug_page(window):
    controller = DebugPage(window)
    return controller.page, controller
