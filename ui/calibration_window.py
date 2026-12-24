"""Stick calibration and fine-tuning window (USB wired DualSense only).

The window is a thin GTK adapter: it builds the widgets/static copy, forwards
button/input callbacks to :class:`CalibrationWorkflow`, runs the 50 ms tick and
renders the pure presenter output.
"""
from __future__ import annotations

from gi.repository import Adw, GLib, Gtk

from ds5.calibration_workflow import CalibrationWorkflow
from ds5.calibrate import FT_SUFFIXES
from ui.calibration_presenter import (
    apply_event, apply_history_view, apply_snapshot, initial_state,
    render_state,
)
from ui.calibration_runtime import (
    EngineCalibrationHost, GtkCalibrationScheduler,
)

FT_LABELS = (
    '左·左边界', '左·上边界', '左·右边界', '左·下边界',
    '右·左边界', '右·上边界', '右·右边界', '右·下边界',
    '左·中心X', '左·中心Y', '右·中心X', '右·中心Y',
)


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

        self._closed = False
        self._force_close = False
        self._rendering = False
        self._buttons = {}
        self._history_rows = []
        self._history_buttons = []
        self._history_sig = None
        self._page_idx = {}
        self._presenter_state = initial_state()
        self._render_view = None

        self._host = EngineCalibrationHost(engine)
        self._scheduler = GtkCalibrationScheduler(
            on_wake=self._on_workflow_wake)
        self.workflow = CalibrationWorkflow(self._host, self._scheduler)
        self._workflow = self.workflow

        self._build_pages()
        try:
            self.window.connect('close-request', self._on_close_request)
        except Exception:
            pass
        self._timer = GLib.timeout_add(self.TICK_MS, self._tick)
        self.workflow.refresh_availability()
        self.workflow.start_preflight()
        self._pump_workflow()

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

    def _button(self, group, title, label, callback, key=None, subtitle=''):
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
        if key is not None:
            self._buttons[button] = key
        return row, button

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
            key='btn_retry')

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
        self._buttons[self.btn_record_before] = 'btn_record_before'
        self._buttons[self.btn_record_after] = 'btn_record_after'
        _, self.btn_undo_temp = self._button(
            g2, '撤销临时校准', '撤销临时校准',
            self._undo_temporary, key='btn_undo_temp',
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
        self._buttons[self.btn_quick] = 'btn_quick'
        self.btn_quick_force = Gtk.Button(label='照样开始')
        self.btn_quick_force.set_valign(Gtk.Align.CENTER)
        self.btn_quick_force.connect('clicked',
                                     lambda *_: self._quick_center(True))
        self.row_force = self._row(
            g, '未静止时', '读数明显不在中心时可照样开始。')
        self.row_force.add_suffix(self.btn_quick_force)
        self._buttons[self.btn_quick_force] = 'btn_quick_force'
        self.btn_four = Gtk.Button(label='开始四步校准')
        self.btn_four.set_valign(Gtk.Align.CENTER)
        self.btn_four.connect('clicked', lambda *_: self._four_begin())
        self.row_four = self._row(
            g, '四步法', '依次推向四个角，每次松开后采一次。')
        self.row_four.add_suffix(self.btn_four)
        self._buttons[self.btn_four] = 'btn_four'
        self.four_status = self._row(g, '四步进度', '未开始')
        self.btn_four_sample = Gtk.Button(label='采样当前步骤')
        self.btn_four_sample.set_valign(Gtk.Align.CENTER)
        self.btn_four_sample.connect('clicked', lambda *_: self._four_sample())
        self.row_four_sample = self._row(g, '当前步骤', '松开并静止后采样。')
        self.row_four_sample.add_suffix(self.btn_four_sample)
        self._buttons[self.btn_four_sample] = 'btn_four_sample'
        self.btn_four_cancel = Gtk.Button(label='取消四步')
        self.btn_four_cancel.set_valign(Gtk.Align.CENTER)
        self.btn_four_cancel.connect('clicked', lambda *_: self._four_cancel())
        self.row_four_cancel = self._row(g, '', '')
        self.row_four_cancel.add_suffix(self.btn_four_cancel)
        self._buttons[self.btn_four_cancel] = 'btn_four_cancel'
        self.center_result = self._row(g, '结果', '-')

    def _build_range_page(self):
        page = self._page('外圈校准')
        g = self._group(page, '外圈校准', '两个摇杆推到底慢慢转圈，各 4 圈。')
        self.range_status = self._row(g, '状态', '未开始')
        self.range_progress = self._row(g, '进度', '-')
        self.range_warn = self._row(g, '提示', '15 秒后可提前完成。')
        _, self.btn_range_start = self._button(
            g, '开始外圈校准', '开始外圈校准', self._range_start,
            key='btn_range_start',
            subtitle='两个摇杆推到底，慢慢转圈。')
        _, self.btn_range_finish = self._button(
            g, '完成外圈校准', '完成外圈校准', self._range_finish,
            key='btn_range_finish',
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
                                lambda *_: self._on_edit_context_changed())
        self.ft_step_dd = Gtk.DropDown.new_from_strings(['1', '5', '10', '50'])
        self.ft_step_dd.set_selected(1)
        try:
            self.ft_step_dd.connect('notify::selected',
                                    lambda *_: self._on_edit_context_changed())
        except Exception:
            pass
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
            self._buttons[minus] = 'btn_ft_nudge'
            self._buttons[plus] = 'btn_ft_nudge'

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
        self._buttons[self.btn_ft_undo] = 'btn_ft_undo'
        self._buttons[self.btn_ft_redo] = 'btn_ft_redo'
        self._buttons[self.btn_ft_start] = 'btn_ft_start'
        self._buttons[self.btn_ft_saved] = 'btn_ft_saved'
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
        self.ft_save_entry.connect('changed', lambda *_: self._on_save_entry_changed())
        self.ft_save_row = self._row(
            g_save, '确认写入', '电量 ≥30% 且输入 SAVE 后可保存。')
        self.ft_save_row.add_suffix(self.ft_save_entry)
        self.btn_ft_save = Gtk.Button(label='永久保存')
        self.btn_ft_save.set_valign(Gtk.Align.CENTER)
        self.btn_ft_save.connect('clicked', lambda *_: self._save_permanent())
        self.ft_save_row.add_suffix(self.btn_ft_save)
        self._buttons[self.btn_ft_save] = 'btn_ft_save'
        _, self.btn_ft_undo_temp = self._button(
            g_save, '撤销临时修改', '撤销临时校准', self._undo_temporary,
            key='btn_undo_temp_ft',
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
        self._buttons[self.btn_history_clear] = 'btn_history_clear'

    # -- workflow pumping / rendering -------------------------------------
    def _get_workflow(self):
        return getattr(self, '_workflow', None) or getattr(self, 'workflow', None)

    def _sync_edit_context(self):
        wf = self._get_workflow()
        if wf is None:
            return
        try:
            current = self.notebook.get_current_page()
        except Exception:
            current = -1
        page_active = current == self._page_idx.get('微调')
        wf.set_edit_context(self._ft_mode(), self._ft_step(), page_active)

    def _ft_mode(self):
        try:
            idx = int(self.ft_mode_dd.get_selected())
        except Exception:
            idx = 0
        return 'circularity' if idx == 1 else 'center'

    def _ft_step(self):
        try:
            idx = int(self.ft_step_dd.get_selected())
        except Exception:
            idx = 1
        options = (1, 5, 10, 50)
        return options[idx if 0 <= idx < len(options) else 1]

    def _on_edit_context_changed(self, *_args):
        self._sync_edit_context()
        self._pump_workflow()

    def _on_save_entry_changed(self, *_args):
        wf = self._get_workflow()
        if wf is None:
            return
        entry = getattr(self, 'ft_save_entry', None)
        if entry is None:
            return
        try:
            text = entry.get_text()
        except Exception:
            text = ''
        wf.set_save_confirm(text)
        if not getattr(self, '_rendering', False):
            self._pump_workflow()

    def _on_workflow_wake(self):
        if getattr(self, '_closed', False):
            return
        wf = self._get_workflow()
        if wf is None:
            return
        wf.drain_completions()
        self._pump_workflow()

    def _pump_workflow(self):
        wf = self._get_workflow()
        if wf is None:
            return
        state = self._presenter_state
        flags = set()
        for event in wf.drain_events():
            result = apply_event(state, event)
            if result:
                flags |= set(result)
        if 'availability' in flags:
            wf.refresh_availability()
        view = None
        if 'history' in flags:
            view = wf.refresh_history()
        snap = wf.snapshot()
        apply_snapshot(state, snap)
        if view is not None:
            apply_history_view(state, view, snap)
        self._render()

    def _set_row_subtitle(self, name, text):
        row = getattr(self, name, None)
        if row is None:
            return
        try:
            row.set_subtitle(text)
        except Exception:
            pass

    def _render(self):
        state = self._presenter_state
        view = render_state(state)
        self._render_view = view
        self._rendering = True
        try:
            self._set_row_subtitle('status_row', view.get('status', ''))
            for key, row in (getattr(self, 'chk_rows', {}) or {}).items():
                try:
                    row.set_subtitle(view.get('checks', {}).get(key, '-'))
                except Exception:
                    pass
            self._set_row_subtitle('row_drift', view.get('drift', '-'))
            self._set_row_subtitle('row_reach', view.get('reach', '-'))
            self._set_row_subtitle('row_ready', view.get('ready', '-'))
            self._set_row_subtitle('row_still', view.get('still', '-'))
            self._set_row_subtitle('row_compare', view.get('compare', '-'))
            self._set_row_subtitle('center_result',
                                   view.get('center_result', '-'))
            self._set_row_subtitle('four_status',
                                   view.get('four_status', '未开始'))
            self._set_row_subtitle('range_status',
                                   view.get('range_status', '未开始'))
            self._set_row_subtitle('range_progress',
                                   view.get('range_progress', '-'))
            self._set_row_subtitle('range_warn',
                                   view.get('range_warn', '-'))
            self._set_row_subtitle('range_result',
                                   view.get('range_result', '-'))
            self._set_row_subtitle('ft_status', view.get('ft_status', '-'))
            self._set_row_subtitle('ft_hint', view.get('ft_hint', '-'))
            self._set_row_subtitle('ft_active', view.get('ft_active', '-'))
            self._set_row_subtitle('ft_battery', view.get('ft_battery', '-'))
            self._set_row_subtitle('ft_save_result',
                                   view.get('save_result', '-'))
            self._set_row_subtitle('history_note',
                                   view.get('history_note', '-'))
            ft_rows = view.get('ft_rows') or []
            for i, label in enumerate(getattr(self, 'ft_value_labels', []) or []):
                try:
                    label.set_text(ft_rows[i] if i < len(ft_rows) else '-')
                except Exception:
                    pass
            buttons_view = view.get('buttons') or {}
            for button, key in list((getattr(self, '_buttons', {}) or {}).items()):
                try:
                    button.set_sensitive(bool(buttons_view.get(key, False)))
                except Exception:
                    pass
            self._render_history_rows(view.get('history_rows') or [])
            if view.get('clear_save_entry'):
                entry = getattr(self, 'ft_save_entry', None)
                if entry is not None:
                    try:
                        entry.set_text('')
                    except Exception:
                        pass
                state['clear_save_entry'] = False
            if view.get('goto_finetune'):
                try:
                    self.notebook.set_current_page(self._page_idx.get('微调'))
                except Exception:
                    pass
                state['goto_finetune'] = False
        finally:
            self._rendering = False

    def _clear_history_rows(self):
        group = getattr(self, 'history_group', None)
        for row in list(getattr(self, '_history_rows', []) or []):
            if group is not None:
                try:
                    group.remove(row)
                except Exception:
                    pass
        self._history_rows = []
        self._history_buttons = []

    def _render_history_rows(self, rows):
        sig = tuple(
            (row.get('kind'), row.get('title'), row.get('subtitle'),
             row.get('button'), tuple(row.get('values') or []))
            for row in rows)
        if sig != getattr(self, '_history_sig', None):
            self._clear_history_rows()
            group = getattr(self, 'history_group', None)
            if group is not None:
                for rowdata in rows:
                    try:
                        row = Adw.ActionRow(
                            title=rowdata.get('title'),
                            subtitle=rowdata.get('subtitle'))
                        try:
                            row.set_title_lines(0)
                            row.set_subtitle_lines(0)
                        except Exception:
                            pass
                        btn = Gtk.Button(label=rowdata.get('button'))
                        btn.set_valign(Gtk.Align.CENTER)
                        vals = list(rowdata.get('values') or [])
                        btn.connect(
                            'clicked',
                            lambda _b, v=vals: self._restore_history(v))
                        row.add_suffix(btn)
                        group.add(row)
                        self._history_rows.append(row)
                        self._history_buttons.append(btn)
                    except Exception:
                        pass
            self._history_sig = sig
        for button, rowdata in zip(getattr(self, '_history_buttons', []) or [],
                                   rows):
            try:
                button.set_sensitive(bool(rowdata.get('enabled')))
            except Exception:
                pass

    # -- command forwarding (UI owns no calibration state) ----------------
    def start_preflight(self):
        wf = self._get_workflow()
        if wf is None:
            return
        wf.start_preflight()
        self._pump_workflow()

    def _record_before(self):
        wf = self._get_workflow()
        if wf is not None:
            wf.record_before()
            self._pump_workflow()

    def _record_after(self):
        wf = self._get_workflow()
        if wf is not None:
            wf.record_after()
            self._pump_workflow()

    def _quick_center(self, force=False):
        wf = self._get_workflow()
        if wf is not None:
            wf.quick_center(force)
            self._pump_workflow()

    def _four_begin(self):
        wf = self._get_workflow()
        if wf is not None:
            wf.four_begin()
            self._pump_workflow()

    def _four_sample(self):
        wf = self._get_workflow()
        if wf is not None:
            wf.four_sample()
            self._pump_workflow()

    def _four_cancel(self):
        wf = self._get_workflow()
        if wf is not None:
            wf.four_cancel()
            self._pump_workflow()

    def _range_start(self):
        wf = self._get_workflow()
        if wf is not None:
            wf.range_start()
            self._pump_workflow()

    def _range_finish(self):
        wf = self._get_workflow()
        if wf is not None:
            wf.range_finish()
            self._pump_workflow()

    def _undo_temporary(self):
        wf = self._get_workflow()
        if wf is not None:
            wf.undo_temporary()
            self._pump_workflow()

    def _nudge_ft(self, index, delta):
        wf = self._get_workflow()
        if wf is not None:
            wf.nudge(index, delta)
            self._pump_workflow()

    def _ft_op(self, op):
        wf = self._get_workflow()
        if wf is not None:
            wf.finetune_op(op)
            self._pump_workflow()

    def _save_permanent(self):
        wf = self._get_workflow()
        if wf is not None:
            wf.save_permanent()
            self._pump_workflow()

    def _restore_history(self, values):
        wf = self._get_workflow()
        if wf is not None:
            wf.restore_history(values)
            self._pump_workflow()

    def _clear_history(self):
        wf = self._get_workflow()
        if wf is not None:
            wf.clear_history()
            self._pump_workflow()

    # -- tick / close / cleanup -------------------------------------------
    def _tick(self):
        if getattr(self, '_closed', False):
            return False
        wf = self._get_workflow()
        if wf is None:
            return True
        host = getattr(self, '_host', None)
        if host is None:
            engine = getattr(self, 'engine', None)
            if engine is not None:
                host = EngineCalibrationHost(engine)
                self._host = host
            else:
                host = getattr(wf, 'host', None)
        if host is None:
            return True
        try:
            self._sync_edit_context()
            snap = host.read_input()
            wf.tick(snap if snap is not None else {})
            self._pump_workflow()
        except Exception:
            pass
        return True

    def _on_close_request(self, *_args):
        if self._force_close:
            self._cleanup()
            return False
        wf = self._get_workflow()
        temp = bool(wf.snapshot().has_unsaved) if wf is not None else False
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
        if getattr(self, '_closed', False):
            return
        self._closed = True
        if getattr(self, '_timer', None) is not None:
            try:
                GLib.source_remove(self._timer)
            except Exception:
                pass
            self._timer = None
        wf = self._get_workflow()
        if wf is not None:
            try:
                wf.close()
            except Exception:
                pass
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
