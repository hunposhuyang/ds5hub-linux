"""Stick calibration and fine-tuning window (USB wired DualSense only)."""
from __future__ import annotations

import math
import threading
import time
from datetime import datetime

from gi.repository import Adw, GLib, Gtk

from ds5 import calibrate
from ds5.runtime_status import RuntimeStatus
from ds5.calibrate import (
    CalibrationError, DriftEstimator, ReachTracker, CenterStillMonitor,
    FinetuneModel, FT_SUFFIXES, measure_sticks, model_max_ft, MIN_SAVE_BATTERY,
    history_key, CENTER_END_DELAY, CENTER_END_SETTLE, RANGE_TICK_SECONDS,
    CENTER_REFUSE_RADIUS, CIRCULARITY_OUTER, CIRCULARITY_INNER,
)

FT_LABELS = (
    '左·左边界', '左·上边界', '左·右边界', '左·下边界',
    '右·左边界', '右·上边界', '右·右边界', '右·下边界',
    '左·中心X', '左·中心Y', '右·中心X', '右·中心Y',
)

DPAD_HATS = {
    0: ('up',), 1: ('up', 'right'), 2: ('right',),
    3: ('down', 'right'), 4: ('down',), 5: ('down', 'left'),
    6: ('left',), 7: ('up', 'left'),
}


def _clip(text, limit=64):
    text = str(text or '')
    return text if len(text) <= limit else text[:limit - 1] + '…'


def _fmt_val(value):
    return str(int(value)) if isinstance(value, int) else '-'


class CalibrationWindow:
    TICK_MS = 50

    def __init__(self, main_window, engine):
        self.main_window = main_window
        self.engine = engine
        self.window = Gtk.Window()
        self.window.set_title('摇杆校准与微调')
        try:
            self.window.set_default_size(940, 780)
            if main_window is not None:
                self.window.set_transient_for(main_window)
            self.window.set_modal(True)
        except Exception:
            pass
        try:
            self.window.set_titlebar(self._make_header())
        except Exception:
            pass
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.window.set_child(root)
        self.notebook = Gtk.Notebook()
        self.notebook.set_vexpand(True)
        root.append(self.notebook)

        self.session = None
        self.info = None
        self.ft_model = None
        self.ft_sent = []
        self._battery_pct = None
        self._busy = False
        self._closed = False
        self._force_close = False
        self._device_connected = True
        self._temp_active = False
        self._range_tracker = None
        self._range_started_at = 0.0
        self._last_range_tick = 0.0
        self._four = None
        self._auto_running = False
        self._auto_latched = False
        self._auto_progress = None
        self._ft_writing = False
        self._ft_pending = False
        self._ft_timer = None
        self._ft_error = ''
        self._status_text = '准备中…'
        self._hint = None
        self._last_snap = None
        self._buttons = {}
        self._history_rows = []
        self._history_buttons = []
        self._page_idx = {}

        self.drift = {'L': DriftEstimator(), 'R': DriftEstimator()}
        self.reach = {'L': ReachTracker(), 'R': ReachTracker()}
        self.still = {'L': CenterStillMonitor(), 'R': CenterStillMonitor()}
        self.before = None
        self.after = None
        self._active_stick = 'left'
        self._dpad_prev = {}
        self._dpad_hold = None
        self._dpad_repeat = 0.0

        self._build_pages()
        try:
            self.window.connect('close-request', self._on_close_request)
        except Exception:
            pass
        self._timer = GLib.timeout_add(self.TICK_MS, self._tick)
        self.start_preflight()

    def _make_header(self):
        bar = Gtk.HeaderBar()
        try:
            title = Adw.WindowTitle(title='摇杆校准与微调',
                                    subtitle='USB 有线 · 先临时后保存')
            bar.set_title_widget(title)
        except Exception:
            pass
        return bar

    # -- widget helpers ----------------------------------------------------
    def _page(self, title):
        page = Adw.PreferencesPage()
        idx = self.notebook.append_page(page, Gtk.Label(label=title))
        self._page_idx[title] = idx
        return page

    def _group(self, page, title, desc=None):
        group = Adw.PreferencesGroup(title=title)
        if desc:
            try:
                group.set_description(desc)
            except Exception:
                try:
                    group = Adw.PreferencesGroup(title=title, description=desc)
                except Exception:
                    pass
        page.add(group)
        return group

    def _row(self, group, title, subtitle=''):
        row = Adw.ActionRow(title=title, subtitle=subtitle)
        try:
            row.set_title_lines(0)
            row.set_subtitle_lines(0)
        except Exception:
            pass
        group.add(row)
        return row

    def _button(self, group, title, label, callback, rule=None, subtitle=''):
        row = Adw.ActionRow(title=title, subtitle=subtitle)
        try:
            row.set_title_lines(0)
            row.set_subtitle_lines(0)
        except Exception:
            pass
        button = Gtk.Button(label=label)
        button.set_valign(Gtk.Align.CENTER)
        button.connect('clicked', lambda *_: callback())
        row.add_suffix(button)
        group.add(row)
        if rule is not None:
            self._buttons[button] = rule
        return row, button

    def _refresh_buttons(self):
        busy = (self._busy or self._closed or self._auto_running
                or self._ft_writing)
        retry = getattr(self, 'btn_retry', None)
        for button, rule in list(self._buttons.items()):
            try:
                enabled = False
                if not busy and (self._device_connected or button is retry):
                    try:
                        enabled = bool(rule())
                    except Exception:
                        enabled = False
                button.set_sensitive(enabled)
            except Exception:
                pass

    def _set_busy(self, busy):
        self._busy = bool(busy)
        self._refresh_buttons()

    def _run(self, fn, on_done=None, on_error=None):
        if (self._busy or self._closed or self._auto_running
                or self._ft_writing):
            return False
        self._set_busy(True)

        def worker():
            result = None
            error = None
            try:
                result = fn()
            except Exception as exc:
                error = exc

            def finish():
                if self._closed:
                    self._busy = False
                    return False
                self._busy = False
                if error is None:
                    if on_done is not None:
                        try:
                            on_done(result)
                        except Exception as exc:
                            self._on_op_error(exc)
                else:
                    if on_error is not None:
                        on_error(error)
                    else:
                        self._on_op_error(error)
                self._refresh_buttons()
                if self._ft_pending and not self._busy:
                    self._ft_pending = False
                    self._schedule_ft_write()
                return False

            try:
                GLib.idle_add(finish)
            except Exception:
                self._busy = False

        try:
            threading.Thread(target=worker, daemon=True).start()
        except Exception as exc:
            self._busy = False
            self._on_op_error(exc)
            return False
        return True

    # -- pages -------------------------------------------------------------
    def _build_pages(self):
        self._build_overview_page()
        self._build_center_page()
        self._build_range_page()
        self._build_finetune_page()
        self._build_history_page()

    def _build_overview_page(self):
        page = self._page('概览与对比')
        g = self._group(page, '校准前检查', '原装、固件、USB 三项通过才能校准。')
        self.status_row = self._row(g, '当前状态', '准备中…')
        self.chk_rows = {}
        for key, title in (('model', '型号'), ('genuine', '原装'),
                           ('fw', '固件'), ('link', '连接'),
                           ('battery', '电量'), ('nvs', '写入保护'),
                           ('serial', '序列号')):
            self.chk_rows[key] = self._row(g, title, '-')
        _, self.btn_retry = self._button(
            g, '重新检查', '重新预检', self.start_preflight,
            rule=lambda: not self._busy and not self._closed)

        g2 = self._group(page, '当前读数与校准前后对比', '松手静止测中心；转圈测外圈。')
        self.row_drift = self._row(g2, '中心偏移（≤0.10 正常）', '-')
        self.row_reach = self._row(g2, '外圈最短（≥0.95 正常）', '-')
        self.row_ready = self._row(g2, '测量状态', '松手并转动摇杆完成测量。')
        self.row_still = self._row(g2, '静止状态', '-')
        self.row_compare = self._row(g2, '对比结果', '-')
        self.btn_record_before = Gtk.Button(label='记录校准前')
        self.btn_record_before.set_valign(Gtk.Align.CENTER)
        self.btn_record_before.connect('clicked', lambda *_: self._record_before())
        self.btn_record_after = Gtk.Button(label='记录校准后')
        self.btn_record_after.set_valign(Gtk.Align.CENTER)
        self.btn_record_after.connect('clicked', lambda *_: self._record_after())
        self.row_record = self._row(g2, '记录对比读数', '两侧都测好后可记录。')
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        box.set_valign(Gtk.Align.CENTER)
        box.append(self.btn_record_before)
        box.append(self.btn_record_after)
        self.row_record.add_suffix(box)
        self._buttons[self.btn_record_before] = lambda: (
            self._both_ready() and self.info is not None)
        self._buttons[self.btn_record_after] = lambda: (
            self._both_ready() and self.info is not None)
        _, self.btn_undo_temp = self._button(
            g2, '撤销临时校准', '撤销临时校准',
            self._undo_temporary,
            rule=lambda: self.info is not None and (
                self._temp_active or (self.ft_model is not None
                                      and self.ft_model.is_dirty())
                or self._range_tracker is not None),
            subtitle='复位后手柄回到上次保存的校准。')

    def _build_center_page(self):
        page = self._page('中心校准')
        g = self._group(page, '中心校准', '松手后读数应回到中心。')
        self.center_status = self._row(
            g, '说明', '快速：松手采样 5 次；四步：依次推向四角松开。')
        self.center_live = self._row(g, '采集状态', '-')
        self.btn_quick = Gtk.Button(label='开始快速校准')
        self.btn_quick.set_valign(Gtk.Align.CENTER)
        self.btn_quick.connect('clicked', lambda *_: self._quick_center(False))
        self.row_quick = self._row(
            g, '快速（默认）', '把手柄平放桌上，松开两个摇杆。')
        self.row_quick.add_suffix(self.btn_quick)
        self._buttons[self.btn_quick] = lambda: (
            self.info is not None and self._four is None
            and self._both_still())
        self.btn_quick_force = Gtk.Button(label='照样开始')
        self.btn_quick_force.set_valign(Gtk.Align.CENTER)
        self.btn_quick_force.connect('clicked',
                                     lambda *_: self._quick_center(True))
        self.row_force = self._row(
            g, '未静止时', '读数明显不在中心时可照样开始。')
        self.row_force.add_suffix(self.btn_quick_force)
        self._buttons[self.btn_quick_force] = lambda: (
            self.info is not None and self._four is None
            and not self._both_still())
        self.btn_four = Gtk.Button(label='开始四步校准')
        self.btn_four.set_valign(Gtk.Align.CENTER)
        self.btn_four.connect('clicked', lambda *_: self._four_begin())
        self.row_four = self._row(
            g, '四步法', '依次推向四个角，每次松开后采一次。')
        self.row_four.add_suffix(self.btn_four)
        self._buttons[self.btn_four] = lambda: (
            self.info is not None and self._four is None
            and self._range_tracker is None)
        self.four_status = self._row(g, '四步进度', '未开始')
        self.btn_four_sample = Gtk.Button(label='采样当前步骤')
        self.btn_four_sample.set_valign(Gtk.Align.CENTER)
        self.btn_four_sample.connect('clicked', lambda *_: self._four_sample())
        self.row_four_sample = self._row(g, '当前步骤', '松开并静止后采样。')
        self.row_four_sample.add_suffix(self.btn_four_sample)
        self._buttons[self.btn_four_sample] = lambda: (
            self.info is not None and self._four is not None
            and self._both_still())
        self.btn_four_cancel = Gtk.Button(label='取消四步')
        self.btn_four_cancel.set_valign(Gtk.Align.CENTER)
        self.btn_four_cancel.connect('clicked', lambda *_: self._four_cancel())
        self.row_four_cancel = self._row(g, '', '')
        self.row_four_cancel.add_suffix(self.btn_four_cancel)
        self._buttons[self.btn_four_cancel] = lambda: self._four is not None
        self.center_result = self._row(g, '结果', '-')

    def _build_range_page(self):
        page = self._page('外圈校准')
        g = self._group(page, '外圈校准', '两个摇杆推到底慢慢转圈，各 4 圈。')
        self.range_status = self._row(g, '状态', '未开始')
        self.range_progress = self._row(g, '进度', '-')
        self.range_warn = self._row(g, '提示', '15 秒后可提前完成。')
        _, self.btn_range_start = self._button(
            g, '开始外圈校准', '开始外圈校准', self._range_start,
            rule=lambda: (self.info is not None and self._range_tracker is None
                          and self._four is None),
            subtitle='两个摇杆推到底，慢慢转圈。')
        _, self.btn_range_finish = self._button(
            g, '完成外圈校准', '完成外圈校准', self._range_finish,
            rule=lambda: (self.info is not None
                          and self._range_tracker is not None
                          and self._range_can_finish()),
            subtitle='每个摇杆转满 4 圈或 15 秒后可用。')
        self.range_result = self._row(g, '结果', '-')

    def _build_finetune_page(self):
        page = self._page('微调')
        g = self._group(page, '微调（12 项）',
                        '校准后仍有偏差时再用；修改先写内存。')
        self.ft_status = self._row(g, '状态', '加载中…')
        self.ft_hint = self._row(g, '操作提示', '-')
        self.ft_active = self._row(g, '当前联动', '手柄/键盘联动')
        ctrl_row = Adw.ActionRow(title='模式与步长', subtitle='中心/边界模式；每次步进值')
        ctrl_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        ctrl_box.set_valign(Gtk.Align.CENTER)
        self.ft_mode_dd = Gtk.DropDown.new_from_strings(
            ['中心调整', '边界调整'])
        self.ft_mode_dd.set_selected(0)
        self.ft_mode_dd.connect('notify::selected',
                                lambda *_: self._refresh_ft_hint())
        self.ft_step_dd = Gtk.DropDown.new_from_strings(['1', '5', '10', '50'])
        self.ft_step_dd.set_selected(1)
        ctrl_box.append(self.ft_mode_dd)
        ctrl_box.append(self.ft_step_dd)
        ctrl_row.add_suffix(ctrl_box)
        try:
            ctrl_row.set_title_lines(0)
            ctrl_row.set_subtitle_lines(0)
        except Exception:
            pass
        g.add(ctrl_row)
        self.ft_rows_box = self._group(page, '细调数值', '左右摇杆四边界 + 中心 X/Y。')
        self.ft_value_labels = []
        self.ft_rows = []
        for i, (suffix, label) in enumerate(zip(FT_SUFFIXES, FT_LABELS)):
            row = Adw.ActionRow(title=f'{suffix} · {label}', subtitle='-')
            try:
                row.set_title_lines(0)
                row.set_subtitle_lines(0)
            except Exception:
                pass
            value_label = Gtk.Label(label='-')
            try:
                value_label.set_width_chars(6)
            except Exception:
                pass
            minus = Gtk.Button(label='−')
            plus = Gtk.Button(label='+')
            minus.set_valign(Gtk.Align.CENTER)
            plus.set_valign(Gtk.Align.CENTER)
            minus.connect('clicked',
                          lambda _b, idx=i: self._nudge_ft(idx, -self._ft_step()))
            plus.connect('clicked',
                         lambda _b, idx=i: self._nudge_ft(idx, self._ft_step()))
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            box.set_valign(Gtk.Align.CENTER)
            box.append(minus)
            box.append(value_label)
            box.append(plus)
            row.add_suffix(box)
            self.ft_rows_box.add(row)
            self.ft_rows.append(row)
            self.ft_value_labels.append(value_label)
            self._buttons[minus] = lambda: self.ft_model is not None and self.info is not None
            self._buttons[plus] = lambda: self.ft_model is not None and self.info is not None

        g_ops = self._group(page, '撤销与恢复', '修改先写入手柄内存。')
        ops_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        ops_box.set_valign(Gtk.Align.CENTER)
        self.btn_ft_undo = Gtk.Button(label='撤销')
        self.btn_ft_redo = Gtk.Button(label='重做')
        self.btn_ft_start = Gtk.Button(label='回到开始')
        self.btn_ft_saved = Gtk.Button(label='回到上次保存')
        self.btn_ft_undo.connect('clicked', lambda *_: self._ft_op('undo'))
        self.btn_ft_redo.connect('clicked', lambda *_: self._ft_op('redo'))
        self.btn_ft_start.connect('clicked', lambda *_: self._ft_op('start'))
        self.btn_ft_saved.connect('clicked', lambda *_: self._ft_op('saved'))
        for b in (self.btn_ft_undo, self.btn_ft_redo,
                  self.btn_ft_start, self.btn_ft_saved):
            b.set_valign(Gtk.Align.CENTER)
            ops_box.append(b)
        self._buttons[self.btn_ft_undo] = lambda: bool(
            self.ft_model and self.ft_model.can_undo())
        self._buttons[self.btn_ft_redo] = lambda: bool(
            self.ft_model and self.ft_model.can_redo())
        self._buttons[self.btn_ft_start] = lambda: bool(
            self.ft_model and self.ft_model.values != self.ft_model.start)
        self._buttons[self.btn_ft_saved] = lambda: bool(
            self.ft_model and self.ft_model.values != self.ft_model.saved)
        self.ft_ops_row = Adw.ActionRow(title='修改操作', subtitle='')
        self.ft_ops_row.add_suffix(ops_box)
        g_ops.add(self.ft_ops_row)

        g_save = self._group(page, '永久保存', '写入存储后断电保持；不可撤销覆盖。')
        self.ft_battery = self._row(g_save, '电量', '读取中…')
        self.ft_save_entry = Gtk.Entry()
        try:
            self.ft_save_entry.set_placeholder_text('输入 SAVE')
        except Exception:
            pass
        self.ft_save_entry.set_width_chars(10)
        self.ft_save_entry.connect('changed', lambda *_: self._refresh_buttons())
        self.ft_save_row = self._row(
            g_save, '确认写入', '电量 ≥30% 且输入 SAVE 后可保存。')
        self.ft_save_row.add_suffix(self.ft_save_entry)
        self.btn_ft_save = Gtk.Button(label='永久保存')
        self.btn_ft_save.set_valign(Gtk.Align.CENTER)
        self.btn_ft_save.connect('clicked', lambda *_: self._save_permanent())
        self.ft_save_row.add_suffix(self.btn_ft_save)
        self._buttons[self.btn_ft_save] = lambda: (
            self.info is not None and self.ft_model is not None
            and self._battery_ok()
            and not self._ft_writing and not self._auto_running
            and self._ft_timer is None and not self._ft_pending
            and self.ft_save_entry.get_text().strip().upper() == 'SAVE')
        _, self.btn_ft_undo_temp = self._button(
            g_save, '撤销临时修改', '撤销临时校准', self._undo_temporary,
            rule=lambda: self.info is not None and (
                self._temp_active or (self.ft_model is not None
                                      and self.ft_model.is_dirty())),
            subtitle='复位手柄并恢复上次保存的校准。')
        self.ft_save_result = self._row(g_save, '保存结果', '-')

    def _build_history_page(self):
        page = self._page('校准记录')
        self.history_group = self._group(
            page, '本机校准记录', '按控制器保存；原始记录不可删除。')
        self.history_note = self._row(self.history_group, '说明', '尚无记录')
        self.btn_history_clear = Gtk.Button(label='清空非原始记录')
        self.btn_history_clear.set_valign(Gtk.Align.CENTER)
        self.btn_history_clear.connect('clicked',
                                       lambda *_: self._clear_history())
        row = Adw.ActionRow(title='管理', subtitle='恢复只写入手柄内存，需再保存。')
        row.add_suffix(self.btn_history_clear)
        self.history_group.add(row)
        self._buttons[self.btn_history_clear] = lambda: (
            self.info is not None and bool(self._history_key()))

    # -- preflight ---------------------------------------------------------
    def _release_session(self):
        session, self.session = self.session, None
        if session is not None:
            try:
                self.engine.release_calibration_session(session)
            except Exception:
                pass

    def start_preflight(self):
        if self._closed:
            return
        self._release_session()
        self.info = None
        self.ft_model = None
        self._temp_active = False
        self._four = None
        self._range_tracker = None
        self.before = self.after = None
        self._reset_trackers()
        self._set_status('正在读取手柄信息…')
        self._update_check_rows(None)
        try:
            session = self.engine.create_calibration_session()
        except Exception as exc:
            self._on_preflight_error(exc)
            return
        self.session = session
        self._set_busy(True)
        self._run_preflight(session)

    def _run_preflight(self, session):
        def worker():
            info = session.preflight(save_baseline=True)
            return info

        def done(info):
            if self._closed or self.session is not session:
                return
            self.info = info
            model = FinetuneModel(info['finetune'], is_edge=info['is_edge'])
            saved = getattr(session, '_saved_ft_baseline', None)
            if saved and calibrate.validate_finetune(saved, info['is_edge']):
                model.saved = list(saved)
            self.ft_model = model
            self.ft_sent = list(model.values)
            self._update_check_rows(info)
            self._update_ft_rows()
            self._update_ft_status()
            try:
                self._populate_history()
            except Exception:
                pass
            self._set_status('检查通过：可以校准（先临时生效）')
            self._refresh_buttons()

        def error(exc):
            self._on_preflight_error(exc)

        # reuse _run but without re-setting busy (already set)
        def run_worker():
            try:
                res = worker()
            except Exception as exc:
                def err_finish():
                    if not self._closed:
                        self._busy = False
                        error(exc)
                        self._refresh_buttons()
                    return False
                GLib.idle_add(err_finish)
                return
            def ok_finish():
                if not self._closed:
                    self._busy = False
                    done(res)
                    self._refresh_buttons()
                return False
            GLib.idle_add(ok_finish)

        try:
            threading.Thread(target=run_worker, daemon=True).start()
        except Exception as exc:
            self._busy = False
            self._on_preflight_error(exc)

    def _on_preflight_error(self, exc):
        self._release_session()
        self._set_status(f'不可校准：{exc}')
        self._update_check_rows(None, error=exc)
        self._refresh_buttons()

    def _set_status(self, text):
        self._status_text = str(text)
        try:
            self.status_row.set_subtitle(_clip(text))
        except Exception:
            pass

    def _on_op_error(self, exc):
        msg = str(exc) or type(exc).__name__
        self._set_status(f'操作失败：{msg}')
        try:
            self.ft_save_result.set_subtitle(_clip(msg))
        except Exception:
            pass

    def _update_check_rows(self, info, error=None):
        rows = self.chk_rows
        if error is not None:
            for key in rows:
                rows[key].set_subtitle('-')
            link = self.engine.calibration_availability()
            rows['link'].set_subtitle(_clip(link.get('message') or '不可用'))
            return
        if not info:
            for key in rows:
                rows[key].set_subtitle('…')
            return
        model = 'DualSense Edge' if info.get('is_edge') else 'DualSense'
        if info.get('color'):
            model += f" · {info.get('color')}"
        board = info.get('board')
        if board and board != 'Unknown' and not board.startswith('Unknown'):
            model += f' · {board}'
        rows['model'].set_subtitle(_clip(model))
        genuine = '是' if info.get('genuine', True) else f"疑似仿冒（{info.get('clone_reason')}）"
        rows['genuine'].set_subtitle(_clip(genuine))
        fw = info.get('firmware_date') or '-'
        if info.get('old_firmware'):
            fw += ' · 过旧'
        rows['fw'].set_subtitle(_clip(fw))
        rows['link'].set_subtitle('USB 有线')
        bat = info.get('battery') or {}
        pct = bat.get('percent') if isinstance(bat, dict) else None
        if pct is None:
            pct = self._battery_pct
        rows['battery'].set_subtitle(
            f'{pct}%' if pct is not None else '读不到')
        nvs = info.get('nvs') or {}
        status = nvs.get('status')
        nvs_text = {'locked': '已锁定（临时态）', 'unlocked': '未锁定',
                    'pending_reboot': '待重启', 'unknown': '未知'}.get(
            status, status or '-')
        rows['nvs'].set_subtitle(_clip(nvs_text))
        serial = info.get('serial') or ''
        if len(serial) > 8:
            serial = serial[:4] + '****' + serial[-4:]
        rows['serial'].set_subtitle(serial or '（无序列号）')

    # -- metrics / live tick ----------------------------------------------
    def _reset_trackers(self):
        for side in ('L', 'R'):
            self.drift[side].reset()
            self.reach[side].reset()
            self.still[side].reset()

    def _metrics(self, side):
        return measure_sticks(self.drift[side], self.reach[side])

    def _both_ready(self):
        if not self._input_ok():
            return False
        l = self._metrics('L')
        r = self._metrics('R')
        return bool(l['ready'] and r['ready'])

    def _input_ok(self):
        if not getattr(self, '_device_connected', True):
            return False
        snap = self._last_snap
        if not snap or not snap.get('input'):
            return False
        inp = snap.get('input') or {}
        ts = inp.get('ts')
        now = snap.get('time')
        if (isinstance(ts, (int, float)) and isinstance(now, (int, float))
                and now - ts > 1.0):
            return False
        return True

    def _both_still(self):
        if not self._input_ok():
            return False
        return bool(self.still['L'].still and self.still['R'].still)

    def _battery_ok(self):
        return self._battery_pct is not None and self._battery_pct >= MIN_SAVE_BATTERY

    def _update_metrics_labels(self):
        l = self._metrics('L')
        r = self._metrics('R')
        def f(v):
            return f'{v:.2f}' if isinstance(v, (int, float)) else '-'
        try:
            self.row_drift.set_subtitle(_clip(
                f'左 {f(l["drift"])} · 右 {f(r["drift"])}'))
            self.row_reach.set_subtitle(_clip(
                f'左 {f(l["min"])} ({l["covered"]}/36) · '
                f'右 {f(r["min"])} ({r["covered"]}/36)'))
            ready = []
            if l['ready']:
                ready.append('左')
            if r['ready']:
                ready.append('右')
            ready_text = '已测好：' + '、'.join(ready) if ready else '松手静止并转动摇杆以采集'
            if not self._input_ok():
                ready_text = '等待手柄输入…'
            self.row_ready.set_subtitle(_clip(ready_text))
            still = '是' if self._both_still() else '否'
            self.row_still.set_subtitle(_clip(
                f'松手静止：{still}（左右摇杆）'))
        except Exception:
            pass

    def _update_compare_label(self):
        if not self.before and not self.after:
            text = '记录校准前/后读数以对比'
        elif self.before and not self.after:
            def _fmt(value):
                return f'{value:.2f}' if isinstance(value, (int, float)) else '-'
            text = (f"已记录校准前：中心 左{_fmt(self.before['L'].get('drift'))}"
                    f" 右{_fmt(self.before['R'].get('drift'))}")
        else:
            parts = []
            for side, name in (('L', '左'), ('R', '右')):
                b = self.before[side] if self.before else {}
                a = self.after[side] if self.after else {}
                bd = b.get('drift')
                ad = a.get('drift')
                bm = b.get('min')
                am = a.get('min')
                if bd is not None and ad is not None:
                    parts.append(f'{name}中心 {bd:.2f}→{ad:.2f}')
                if bm is not None and am is not None:
                    parts.append(f'{name}外圈 {bm:.2f}→{am:.2f}')
            ok = all(
                (self.after[side].get('drift') or 0) <= 0.10
                and (self.after[side].get('min') or 0) >= 0.95
                for side in ('L', 'R'))
            text = '；'.join(parts) + (' · 正常' if ok else ' · 仍有偏差')
        try:
            self.row_compare.set_subtitle(_clip(text))
        except Exception:
            pass

    def _record_before(self):
        self.before = {'L': self._metrics('L'), 'R': self._metrics('R')}
        self._update_compare_label()

    def _record_after(self):
        self.after = {'L': self._metrics('L'), 'R': self._metrics('R')}
        self._update_compare_label()

    # -- center calibration ------------------------------------------------
    def _quick_center(self, force):
        if not self.session or self.info is None:
            return
        if not force and not self._both_still():
            self.center_result.set_subtitle('摇杆未松开：松开、静止后才可采样')
            return
        session = self.session

        def work():
            session.quick_center_calibration()
            return True

        self._run(work, lambda _r: self._on_calibrated('中心校准已完成（临时生效）'),
                  self._on_op_error)

    def _four_begin(self):
        if not self.session or self.info is None:
            return
        session = self.session

        def work():
            session.ensure_locked()
            session.center_begin()
            return True

        def done(_r):
            self._four = {'idx': 0}
            self._update_four_status()

        self._run(work, done, self._on_op_error)

    def _four_prompt(self):
        corners = ('左上角', '右上角', '左下角', '右下角')
        if not self._four:
            return '未开始'
        idx = self._four.get('idx', 0)
        idx = max(0, min(3, idx))
        still = '已静止' if self._both_still() else '等待松开静止…'
        return f'第 {idx + 1}/4 步：把两个摇杆推到{corners[idx]}，再松开 · {still}'

    def _update_four_status(self):
        try:
            self.four_status.set_subtitle(_clip(self._four_prompt()))
        except Exception:
            pass

    def _four_sample(self):
        if not self.session or not self._four:
            return
        if not self._both_still():
            self.four_status.set_subtitle('摇杆未松开或未静止：松开后再采样')
            return
        session = self.session
        idx = int(self._four.get('idx', 0))
        last = idx >= 3

        def work():
            session.center_sample()
            if last:
                session._sleep(CENTER_END_DELAY)
                session._sleep(CENTER_END_SETTLE)
                session.center_end()
            return True

        def done(_r):
            if last:
                self._four = None
                self._on_calibrated('四步中心校准已完成（临时生效）')
            else:
                self._four['idx'] = idx + 1
                self._update_four_status()

        self._run(work, done, self._on_op_error)

    def _four_cancel(self):
        if self._four is None:
            return
        self._four = None
        self._update_four_status()
        self.four_status.set_subtitle('已取消四步；正在复位手柄内存…')
        session = self.session
        if session is None:
            return

        def done(_result):
            self.four_status.set_subtitle('已取消四步并复位手柄内存')
            self.center_result.set_subtitle('四步校准已取消')
            self._temp_active = False
            self._reset_trackers()
            self._set_status('已取消四步校准')

        self._run(lambda: session.cancel_in_progress(), done,
                  self._on_op_error)

    # -- range calibration -------------------------------------------------
    def _range_can_finish(self):
        tracker = self._range_tracker
        if tracker is None:
            return False
        elapsed = time.monotonic() - self._range_started_at
        return tracker.can_finish(elapsed)

    def _range_start(self):
        if not self.session or self.info is None:
            return
        session = self.session

        def work():
            return session.start_range()

        def done(tracker):
            self._range_tracker = tracker
            self._range_started_at = time.monotonic()
            self._last_range_tick = 0.0
            self.range_status.set_subtitle(
                '进行中：两个摇杆推到底，慢慢转圈（各 4 圈）')
            self.range_result.set_subtitle('-')
            self._refresh_buttons()

        self._run(work, done, self._on_op_error)

    def _update_range_labels(self, now):
        tracker = self._range_tracker
        if tracker is None:
            return
        elapsed = now - self._range_started_at
        parts = []
        for side, name in (('L', '左'), ('R', '右')):
            parts.append(
                f'{name} {tracker.circles[side]}/4 圈 · 覆盖 '
                f'{tracker.cover[side] * 100:.0f}%')
        text = ' · '.join(parts) + f' · {elapsed:.0f}s'
        try:
            self.range_progress.set_subtitle(_clip(text))
            if tracker.can_finish(elapsed):
                lacking = tracker.lacking()
                if lacking:
                    names = '、'.join('左摇杆' if s == 'L' else '右摇杆' for s in lacking)
                    self.range_warn.set_subtitle(
                        _clip(f'{names}还没转满一圈：现在完成读数可能不准'))
                else:
                    self.range_warn.set_subtitle('已满足完成条件（4 圈）')
            else:
                self.range_warn.set_subtitle('每个摇杆转满 4 圈，或 15 秒后提前完成')
        except Exception:
            pass

    def _range_finish(self):
        if not self.session or self._range_tracker is None:
            return
        if not self._range_can_finish():
            return
        session = self.session
        lacking = bool(self._range_tracker.lacking())

        def work():
            session.finish_range()
            return True

        def done(_r):
            self._range_tracker = None
            self.range_status.set_subtitle('已完成（临时生效）')
            self.range_result.set_subtitle(
                '尚未转满一圈仍完成' if lacking else '已完成')
            self._on_calibrated('外圈校准已完成（临时生效）')

        self._run(work, done, self._on_op_error)

    # -- calibrated / undo -------------------------------------------------
    def _on_calibrated(self, message):
        self._temp_active = True
        self.after = None
        self._reset_trackers()
        self._update_compare_label()
        self._set_status(message)
        try:
            self.center_result.set_subtitle(_clip(message))
        except Exception:
            pass
        if self.session is not None:
            self._update_check_rows(self.info)
        self._refresh_buttons()

    def _undo_temporary(self):
        if not self.session:
            return
        session = self.session
        baseline = getattr(session, '_saved_ft_baseline', None)

        def work():
            try:
                session.cancel_range_best_effort()
            except Exception:
                pass
            session.undo_temporary(expect_values=baseline)
            values = session.load_finetune()
            return values

        def done(values):
            self._range_tracker = None
            self._four = None
            self._temp_active = False
            self.after = None
            self._reset_trackers()
            if self.ft_model is not None and values:
                self.ft_model = FinetuneModel(values, is_edge=self.info['is_edge'])
                if baseline and calibrate.validate_finetune(baseline, self.info['is_edge']):
                    self.ft_model.saved = list(baseline)
                self.ft_sent = list(values)
                self._update_ft_rows()
                self._update_ft_status()
            self._set_status('已撤销临时校准')
            self._update_compare_label()
            try:
                self._populate_history()
            except Exception:
                pass
            self._refresh_buttons()

        self._run(work, done, self._on_op_error)

    # -- fine-tune editing -------------------------------------------------
    def _ft_max(self):
        if self.ft_model is not None:
            return self.ft_model.max_value
        return model_max_ft(bool(self.info and self.info.get('is_edge')))

    def _ft_step(self):
        try:
            idx = int(self.ft_step_dd.get_selected())
        except Exception:
            idx = 1
        options = (1, 5, 10, 50)
        return options[idx if 0 <= idx < len(options) else 1]

    def _ft_mode(self):
        try:
            idx = int(self.ft_mode_dd.get_selected())
        except Exception:
            idx = 0
        return 'circularity' if idx == 1 else 'center'

    def _refresh_ft_hint(self):
        if self.ft_model is None:
            return
        if self._ft_mode() == 'center':
            hint = '移动摇杆选择一侧，松开后用十字键/方向键调中心'
        else:
            hint = '把摇杆推向要调的边缘，用十字键朝外/朝内调'
        try:
            self.ft_hint.set_subtitle(_clip(hint))
        except Exception:
            pass

    def _update_ft_rows(self):
        model = self.ft_model
        for i, label in enumerate(self.ft_value_labels):
            try:
                if model is None:
                    label.set_text('-')
                else:
                    value = model.values[i]
                    diff = value - model.saved[i]
                    text = f'{value}' + (f' ({diff:+d})' if diff else '')
                    label.set_text(text)
            except Exception:
                pass

    def _update_ft_status(self):
        model = self.ft_model
        try:
            if model is None:
                self.ft_status.set_subtitle('微调不可用')
            else:
                state = '未保存' if model.is_dirty() else '已同步'
                if self._ft_error:
                    state = f'写入失败：{self._ft_error}'
                self.ft_status.set_subtitle(_clip(
                    f'{state} · 上限 {model.max_value} · 步长 {self._ft_step()}'))
            self._refresh_ft_hint()
        except Exception:
            pass

    def _nudge_ft(self, index, delta):
        if (self.ft_model is None or self._ft_writing or self._auto_running
                or self._busy):
            return
        self.ft_model.adjust(index, delta)
        self._ft_changed()

    def _ft_changed(self, write=True):
        self._update_ft_rows()
        self._update_ft_status()
        self._refresh_buttons()
        if write:
            self._schedule_ft_write()

    def _ft_op(self, op):
        model = self.ft_model
        if (model is None or self._ft_writing or self._auto_running
                or self._busy):
            return
        changed = False
        if op == 'undo':
            changed = model.undo()
        elif op == 'redo':
            changed = model.redo()
        elif op == 'start':
            changed = model.to_start()
        elif op == 'saved':
            changed = model.to_saved()
        if changed:
            self._ft_changed()

    def _schedule_ft_write(self):
        if self._ft_timer is not None or self._closed:
            return
        try:
            self._ft_timer = GLib.timeout_add(90, self._flush_ft_write)
        except Exception:
            self._ft_timer = None
            self._flush_ft_write()

    def _flush_ft_write(self):
        self._ft_timer = None
        if self._closed or not self.session or self.ft_model is None:
            return False
        if self._busy or self._auto_running:
            self._ft_pending = True
            return False
        if self._ft_writing:
            self._ft_pending = True
            return False
        values = list(self.ft_model.values)
        if values == self.ft_sent:
            return False
        self._ft_writing = True
        self._refresh_buttons()
        session = self.session
        self._ft_error = ''

        def worker():
            ok = True
            err = None
            try:
                session.write_finetune(values)
            except Exception as exc:
                ok = False
                err = exc
            if ok and session.history and self.info and self.info.get('serial'):
                try:
                    key = history_key(self.info['serial'])
                    session.history.add_entry(key, {
                        'id': f'ft-{int(time.time() * 1000)}',
                        'ts': time.time(),
                        'type': 'finetune',
                        'values': list(values),
                        'saved': False,
                        'note': '',
                    })
                except Exception:
                    # History persistence must never roll back a device write.
                    pass

            def finish():
                self._ft_writing = False
                if self._closed:
                    return False
                if ok:
                    self.ft_sent = list(values)
                    if self._ft_pending:
                        self._ft_pending = False
                        self._schedule_ft_write()
                else:
                    self._ft_error = str(err) or type(err).__name__
                    if (self.ft_model is not None
                            and list(self.ft_model.values) == list(values)):
                        self.ft_model.values = list(self.ft_sent)
                    self._update_ft_rows()
                    self._update_ft_status()
                self._refresh_buttons()
                return False

            try:
                GLib.idle_add(finish)
            except Exception:
                self._ft_writing = False

        try:
            threading.Thread(target=worker, daemon=True).start()
        except Exception as exc:
            self._ft_writing = False
            self._ft_error = str(exc)
            self._update_ft_status()
        return False

    def _handle_controller_finetune(self, inp, now):
        if self.ft_model is None or self.info is None:
            return
        if (self._busy or self._ft_writing or self._auto_running
                or not self._input_ok()):
            self._dpad_prev = {}
            self._dpad_hold = None
            self._auto_latched = False
            return
        try:
            current_page = self.notebook.get_current_page()
        except Exception:
            current_page = -1
        if current_page != self._page_idx.get('微调'):
            self._dpad_prev = {}
            self._dpad_hold = None
            self._auto_latched = False
            return
        norm = inp.get('sticks_norm') or {}
        lx, ly = float(norm.get('lx', 0.0)), float(norm.get('ly', 0.0))
        rx, ry = float(norm.get('rx', 0.0)), float(norm.get('ry', 0.0))
        if math.hypot(lx, ly) > 0.35:
            self._active_stick = 'left'
        elif math.hypot(rx, ry) > 0.35:
            self._active_stick = 'right'
        stick = self._active_stick
        x, y = (lx, ly) if stick == 'left' else (rx, ry)
        try:
            self.ft_active.set_subtitle(_clip(
                f'当前联动：{"左" if stick == "left" else "右"}摇杆 · '
                f'{self._ft_mode() == "center" and "中心" or "边界"}'))
        except Exception:
            pass
        hat = inp.get('dpad')
        pressed = {d: True for d in DPAD_HATS.get(hat, ())} if isinstance(hat, int) else {}
        new_dirs = [d for d in pressed if not self._dpad_prev.get(d)]
        if pressed:
            if self._dpad_hold is None:
                self._dpad_hold = now
            held = now - self._dpad_hold
            if not new_dirs and held >= 0.4 and now - self._dpad_repeat >= 0.15:
                new_dirs = list(pressed.keys())
                self._dpad_repeat = now
        else:
            self._dpad_hold = None
        self._dpad_prev = pressed
        if new_dirs:
            press = {d: True for d in new_dirs}
            if self._ft_mode() == 'center':
                result = self.ft_model.apply_center(
                    stick, press, self._ft_step(), x, y)
            else:
                result = self.ft_model.apply_circularity(
                    stick, press, self._ft_step(), x, y)
            if result is not None:
                self._ft_changed()
        # L2/R2 auto outer search (circularity mode, stick at an edge)
        l2 = int(inp.get('l2') or 0)
        r2 = int(inp.get('r2') or 0)
        triggered = l2 > 128 or r2 > 128
        if not triggered:
            self._auto_latched = False
        if (triggered and not self._auto_latched and not self._auto_running
                and self._ft_mode() == 'circularity'
                and max(abs(x), abs(y)) > CIRCULARITY_OUTER
                and min(abs(x), abs(y)) <= CIRCULARITY_INNER):
            self._auto_latched = True
            self._start_auto_outer(stick, x, y)

    def _start_auto_outer(self, stick, x, y):
        if (not self.session or self.ft_model is None
                or self._busy or self._ft_writing):
            return
        model = self.ft_model
        search = calibrate.AutoOuterSearch(model, stick, x, y)
        if not search.active:
            return
        if self._ft_timer is not None:
            try:
                GLib.source_remove(self._ft_timer)
            except Exception:
                pass
            self._ft_timer = None
        self._ft_pending = False
        self._auto_running = True
        self._refresh_buttons()
        values = list(model.values)
        session = self.session
        horizontal = search.suffix.endswith('L') or search.suffix.endswith('R')

        def worker():
            for _ in range(21):
                value = search.candidate(values)
                if value is None:
                    break
                values[search.idx] = int(value)
                session.write_finetune(values)
                self._auto_progress = list(values)
                session._sleep(0.06)
                snap = self._read_input_snapshot()
                inp = snap.get('input') or {}
                norm = inp.get('sticks_norm') or {}
                if stick == 'left':
                    axis = norm.get('lx' if horizontal else 'ly', 0.0)
                else:
                    axis = norm.get('rx' if horizontal else 'ry', 0.0)
                if search.observe(abs(float(axis))):
                    break
            return values

        def done(final_values):
            self._auto_running = False
            self._auto_progress = None
            if self.ft_model is not None and final_values:
                self.ft_model.set_values(final_values, record=True)
                self.ft_sent = list(final_values)
                self._ft_changed(write=False)
            if self._ft_pending and not self._busy:
                self._ft_pending = False
                self._schedule_ft_write()
            self._refresh_buttons()

        def error(exc):
            self._auto_running = False
            partial = self._auto_progress
            self._auto_progress = None
            if (self.ft_model is not None and partial is not None
                    and list(partial) != list(self.ft_sent)):
                self.ft_model.set_values(partial, record=True)
                self.ft_sent = list(partial)
                self._ft_changed(write=False)
            if self._ft_pending and not self._busy:
                self._ft_pending = False
                self._schedule_ft_write()
            self._refresh_buttons()
            self._on_op_error(exc)

        # dedicated worker (does not block normal UI)
        def run():
            try:
                res = worker()
            except Exception as exc:
                def err_f():
                    if not self._closed:
                        error(exc)
                    return False
                GLib.idle_add(err_f)
                return
            def ok_f():
                if not self._closed:
                    done(res)
                return False
            GLib.idle_add(ok_f)
        try:
            threading.Thread(target=run, daemon=True).start()
        except Exception as exc:
            self._auto_running = False
            self._on_op_error(exc)

    # -- save / history ----------------------------------------------------
    def _save_permanent(self):
        if not self.session or self.ft_model is None or self.info is None:
            return
        if not self._battery_ok():
            self.ft_save_result.set_subtitle('电量低于 30%，充电后才能保存')
            return
        if self.ft_save_entry.get_text().strip().upper() != 'SAVE':
            self.ft_save_result.set_subtitle('请输入 SAVE 确认')
            return
        session = self.session
        values = list(self.ft_model.values)
        serial = self.info.get('serial') or ''
        if self._ft_timer is not None:
            try:
                GLib.source_remove(self._ft_timer)
            except Exception:
                pass
            self._ft_timer = None
        self._ft_pending = False

        def work():
            return session.save_permanent(expected_values=values)

        def done(result):
            if self.ft_model is not None:
                self.ft_model.mark_saved()
            session._saved_ft_baseline = list(values)
            history_error = False
            if session.history and serial:
                try:
                    key = history_key(serial)
                    session.history.set_saved_values(key, values)
                    session.history.add_entry(key, {
                        'id': f'flash-{int(time.time() * 1000)}',
                        'ts': time.time(),
                        'type': 'save',
                        'before': self.before,
                        'after': self.after,
                        'values': list(values),
                        'saved': True,
                        'note': 'Edge 保存后需重启' if self.info.get('is_edge') else '',
                    })
                except Exception:
                    history_error = True
            self._temp_active = False
            self.ft_save_entry.set_text('')
            if isinstance(result, dict) and result.get('nvs') and self.info is not None:
                self.info['nvs'] = result['nvs']
            pending = bool(result.get('pending_reboot')) if isinstance(result, dict) else False
            msg = '已永久保存'
            if pending or (self.info and self.info.get('is_edge')):
                msg = '已永久保存；请拔掉 USB 等 10 秒再插上（Edge）'
            if history_error:
                msg += '（本机记录写入失败）'
            self.ft_save_result.set_subtitle(_clip(msg))
            self._set_status(msg)
            self._update_ft_status()
            self._update_check_rows(self.info)
            try:
                self._populate_history()
            except Exception:
                pass
            self._refresh_buttons()

        self._run(work, done, self._on_op_error)

    def _history_key(self):
        if self.info and self.info.get('serial'):
            return history_key(self.info['serial'])
        return ''

    def _populate_history(self):
        for row in getattr(self, '_history_rows', []):
            try:
                self.history_group.remove(row)
            except Exception:
                pass
        for button in getattr(self, '_history_buttons', []):
            self._buttons.pop(button, None)
        self._history_buttons = []
        self._history_rows = []
        if not self.session or not self.session.history:
            try:
                self.history_note.set_subtitle('无历史存储')
            except Exception:
                pass
            return
        key = self._history_key()
        if not key:
            try:
                self.history_note.set_subtitle('无序列号：不保存微调记录')
            except Exception:
                pass
            return
        entry = self.session.history.get(key)
        if not entry:
            try:
                self.history_note.set_subtitle('暂无记录')
            except Exception:
                pass
            return
        try:
            self.history_note.set_subtitle(_clip(
                f"控制器 {key[-4:]} · 原始记录与历史"))
        except Exception:
            pass
        original = entry.get('original')
        if original:
            vals = ' '.join(str(v) for v in original.get('values', []))
            row = Adw.ActionRow(title='原始记录（不可删）',
                                subtitle=_clip(vals, 64))
            try:
                row.set_title_lines(0)
                row.set_subtitle_lines(0)
            except Exception:
                pass
            btn = Gtk.Button(label='恢复原始')
            btn.set_valign(Gtk.Align.CENTER)
            btn.connect('clicked', lambda _b, v=original.get('values'): self._restore_history(v))
            row.add_suffix(btn)
            self.history_group.add(row)
            self._history_rows.append(row)
            self._history_buttons.append(btn)
            self._buttons[btn] = lambda: self.ft_model is not None and self.info is not None
        for item in reversed(entry.get('entries') or []):
            if item.get('type') == 'finetune':
                continue
            device = '保存' if item.get('saved') else '记录'
            ts = item.get('ts')
            try:
                when = datetime.fromtimestamp(float(ts)).strftime('%m-%d %H:%M')
            except Exception:
                when = '-'
            vals = item.get('values') or []
            row = Adw.ActionRow(
                title=f"{when} · {item.get('type') or '记录'} · {device}",
                subtitle=_clip(' '.join(str(v) for v in vals), 64))
            try:
                row.set_title_lines(0)
                row.set_subtitle_lines(0)
            except Exception:
                pass
            restore = Gtk.Button(label='恢复')
            restore.set_valign(Gtk.Align.CENTER)
            restore.connect('clicked', lambda _b, v=vals: self._restore_history(v))
            row.add_suffix(restore)
            self.history_group.add(row)
            self._history_rows.append(row)
            self._history_buttons.append(restore)
            self._buttons[restore] = lambda: self.ft_model is not None and self.info is not None
        self._refresh_buttons()

    def _restore_history(self, values):
        if not self.session or self.ft_model is None:
            return
        if not calibrate.validate_finetune(values, bool(self.info and self.info.get('is_edge'))):
            self._set_status('记录数值无效')
            return
        session = self.session
        vals = list(values)

        def work():
            session.write_finetune(vals)
            return True

        def done(_r):
            self.ft_model.set_values(vals, record=True)
            self.ft_sent = list(vals)
            self._ft_changed(write=False)
            self._set_status('已恢复到内存（需永久保存）')
            try:
                self.notebook.set_current_page(self._page_idx.get('微调'))
            except Exception:
                pass

        self._run(work, done, self._on_op_error)

    def _clear_history(self):
        if not self.session or not self.session.history:
            return
        key = self._history_key()
        if not key:
            return
        try:
            self.session.history.clear(key)
        except Exception as exc:
            self._set_status(f'清空失败: {exc}')
            return
        try:
            self._populate_history()
        except Exception:
            pass
        self._set_status('已清空非原始记录')

    # -- tick / cleanup ----------------------------------------------------
    def _read_input_snapshot(self):
        getter = getattr(self.engine, 'debug_input', None)
        if callable(getter):
            try:
                return getter()
            except Exception:
                pass
        status_getter = getattr(self.engine, 'runtime_status', None)
        if callable(status_getter):
            try:
                status = status_getter()
                input_fn = getattr(status, 'input', None)
                if callable(input_fn):
                    return input_fn()
            except Exception:
                pass
        return RuntimeStatus.from_engine_like(self.engine).input()

    def _tick(self):
        if self._closed:
            return False
        try:
            snap = self._read_input_snapshot()
            self._last_snap = snap
            connected = bool((snap.get('device') or {}).get('connected', True))
            if connected != self._device_connected:
                self._device_connected = connected
                if not connected and self.info is not None:
                    self._set_status('手柄已断开，请重新连接后点重新预检')
                    self._reset_trackers()
            inp = snap.get('input')
            now = snap.get('time') or time.monotonic()
            if not self._device_connected:
                self._update_metrics_labels()
                self._update_battery_label()
                self._refresh_buttons()
                return True
            if inp:
                norm = inp.get('sticks_norm') or {}
                lx, ly = norm.get('lx', 0.0), norm.get('ly', 0.0)
                rx, ry = norm.get('rx', 0.0), norm.get('ry', 0.0)
                for side, (x, y) in (('L', (lx, ly)), ('R', (rx, ry))):
                    self.drift[side].push(now, x, y)
                    self.reach[side].push(x, y)
                    self.still[side].push(now, x, y)
                if self._range_tracker is not None:
                    self._range_tracker.feed('L', lx, ly)
                    self._range_tracker.feed('R', rx, ry)
                    if now - self._last_range_tick >= RANGE_TICK_SECONDS:
                        self._last_range_tick = now
                        self._range_tracker.tick()
                    self._update_range_labels(now)
                self._update_metrics_labels()
                self._handle_controller_finetune(inp, now)
                bat = inp.get('battery')
                if bat is not None:
                    self._battery_pct = bat
            else:
                self._update_metrics_labels()
            self._update_battery_label()
            self._update_ft_status()
            self._refresh_buttons()
        except Exception:
            pass
        return True

    def _update_battery_label(self):
        pct = self._battery_pct
        if pct is None:
            text = '电量未知（永久保存需 ≥30%）'
        elif pct < MIN_SAVE_BATTERY:
            text = f'电量 {pct}%（低于 30%，充电后才能永久保存）'
        else:
            text = f'电量 {pct}%（可保存）'
        try:
            self.ft_battery.set_subtitle(_clip(text))
        except Exception:
            pass
        if self.info is not None:
            try:
                self.chk_rows['battery'].set_subtitle(
                    f'{pct}%' if pct is not None else '读不到')
            except Exception:
                pass

    def _on_close_request(self, *_args):
        if self._force_close:
            self._cleanup()
            return False
        temp = (self._temp_active
                or (self.ft_model is not None and self.ft_model.is_dirty())
                or self._range_tracker is not None
                or self._four is not None
                or self._auto_running)
        if not temp:
            self._cleanup()
            return False
        try:
            from ui.app import _present_message_dialog
        except Exception:
            self._cleanup()
            return False

        def on_response(dialog, response):
            try:
                dialog.close()
            except Exception:
                pass
            if response == 'close':
                self._force_close = True
                self._cleanup()
                try:
                    self.window.destroy()
                except Exception:
                    pass

        try:
            _present_message_dialog(
                self.window, '有未保存的临时校准',
                '当前校准只在手柄内存中，断电或重启后恢复上次保存的校准。\n'
                '仍然关闭吗？',
                (('cancel', '继续校准', None), ('close', '仍然关闭', 'DESTRUCTIVE')),
                default_response='cancel', close_response='cancel',
                on_response=on_response)
        except Exception:
            self._cleanup()
            return False
        return True

    def _cleanup(self):
        if self._closed:
            return
        self._closed = True
        if getattr(self, '_timer', None) is not None:
            try:
                GLib.source_remove(self._timer)
            except Exception:
                pass
            self._timer = None
        if self._ft_timer is not None:
            try:
                GLib.source_remove(self._ft_timer)
            except Exception:
                pass
            self._ft_timer = None
        self._release_session()
        if self.main_window is not None:
            try:
                if getattr(self.main_window, '_calibration_window', None) is self:
                    self.main_window._calibration_window = None
            except Exception:
                pass


def open_calibration_window(main_window, engine):
    existing = getattr(main_window, '_calibration_window', None)
    if existing is not None and not getattr(existing, '_closed', True):
        try:
            existing.window.present()
            return existing
        except Exception:
            pass
    window = CalibrationWindow(main_window, engine)
    try:
        main_window._calibration_window = window
    except Exception:
        pass
    window.window.present()
    return window
