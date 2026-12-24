"""Pure presenter tests for calibration window copy, buttons and history rows."""
from __future__ import annotations

import copy
import dataclasses
import sys
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5.calibration_workflow import WorkflowEvent, WorkflowSnapshot  # noqa: E402
from ui import calibration_presenter as P  # noqa: E402


def _model(*, values=None, saved=None, start=None, max_value=65535,
           can_undo=False, can_redo=False, dirty=False):
    values = list(values or [1000] * 12)
    return {
        'values': values,
        'saved': list(saved if saved is not None else values),
        'start': list(start if start is not None else values),
        'max_value': max_value,
        'can_undo': can_undo,
        'can_redo': can_redo,
        'dirty': dirty,
    }


def _info(**overrides):
    info = {
        'is_edge': False,
        'serial': 'A12305TEST000001',
        'firmware_date': 'Jan 29 2024',
        'color': 'Starlight Blue',
        'board': 'BDM-030',
        'genuine': True,
        'clone_reason': '',
        'old_firmware': False,
        'nvs': {'status': 'locked'},
        'finetune': [1000] * 12,
        'battery': {'percent': 80},
        'battery_ok': True,
    }
    info.update(overrides)
    return info


def _metrics(drift=0.01, minv=0.97, covered=36, ready=True, short=0,
             side_short=0):
    return {
        'L': {'drift': drift, 'min': minv, 'covered': covered,
              'ready': ready, 'short': side_short},
        'R': {'drift': drift, 'min': minv, 'covered': covered,
              'ready': ready, 'short': short},
    }


def snap(**overrides):
    base = dict(
        phase='ready',
        closed=False,
        preflight_error=None,
        availability={'available': True, 'reason': None,
                      'message': 'USB 直连', 'session_active': True},
        info=_info(),
        busy=False,
        busy_kind=None,
        model=_model(),
        sent=[1000] * 12,
        temp_active=False,
        ft_error='',
        ft_writing=False,
        ft_pending=False,
        debounce_scheduled=False,
        connected=True,
        input_ok=True,
        both_still=False,
        both_ready=False,
        active_stick='left',
        metrics=_metrics(ready=False),
        battery_pct=80,
        battery_ok=True,
        auto_running=False,
        auto_latched=False,
        four_active=False,
        four_idx=0,
        range_active=False,
        range_can_finish=False,
        range_raw=None,
        before=None,
        after=None,
        mode='center',
        step=5,
        page_active=True,
        history_state='uninitialized',
        save_confirm_text='',
        has_unsaved=False,
    )
    base.update(overrides)
    return WorkflowSnapshot(**base)


def _apply(state, snapshot):
    P.apply_snapshot(state, snapshot)
    return P.render_state(state)


class InitialAndEventTests(unittest.TestCase):
    def test_initial_state_and_render(self):
        state = P.initial_state()
        view = P.render_state(state)
        self.assertEqual(view['status'], '准备中…')
        self.assertEqual(view['checks']['model'], '-')
        self.assertEqual(view['ready'], '松手并转动摇杆完成测量。')
        self.assertEqual(view['four_status'], '未开始')
        self.assertEqual(view['range_status'], '未开始')
        self.assertEqual(view['range_warn'], '15 秒后可提前完成。')
        self.assertEqual(view['ft_status'], '加载中…')
        self.assertEqual(view['ft_active'], '手柄/键盘联动')
        self.assertEqual(view['ft_rows'], ['-'] * 12)
        self.assertEqual(view['ft_battery'], '读取中…')
        self.assertEqual(view['save_result'], '-')
        self.assertEqual(view['history_note'], '尚无记录')

    def test_preflight_phase_and_events(self):
        state = P.initial_state()
        view = _apply(state, snap(phase='preflighting', info=None,
                                  model=None, availability={
                                      'available': True, 'reason': None,
                                      'message': 'USB 直连',
                                      'session_active': False}))
        self.assertEqual(view['status'], '正在读取手柄信息…')
        self.assertEqual(view['checks'], {k: '…' for k in P.CHECK_KEYS})

        flags = P.apply_event(state, WorkflowEvent('preflight_failed', {
            'exc': RuntimeError('boom')}))
        self.assertEqual(flags, {'availability'})
        self.assertEqual(state['status'], '不可校准：boom')
        self.assertEqual({k: v for k, v in state['checks'].items()
                          if k != 'link'}, {k: '-' for k in P.CHECK_KEYS
                                            if k != 'link'})
        view = _apply(state, snap(
            phase='error', preflight_error='boom', info=None, model=None,
            availability={'available': False, 'reason': 'bluetooth',
                          'message': '仅支持 USB 有线连接校准',
                          'session_active': False}))
        self.assertEqual(state['status'], '不可校准：boom')
        self.assertEqual(view['checks'], {
            **{k: '-' for k in P.CHECK_KEYS},
            'link': '仅支持 USB 有线连接校准'})

        state = P.initial_state()
        flags = P.apply_event(state, WorkflowEvent('preflight_ok',
                                                   {'info': _info()}))
        self.assertEqual(flags, {'availability', 'history'})
        self.assertEqual(state['status'], '检查通过：可以校准（先临时生效）')
        view = _apply(state, snap())
        self.assertEqual(view['checks']['model'],
                         'DualSense · Starlight Blue · BDM-030')
        self.assertEqual(view['checks']['genuine'], '是')
        self.assertEqual(view['checks']['fw'], 'Jan 29 2024')
        self.assertEqual(view['checks']['link'], 'USB 有线')
        self.assertEqual(view['checks']['battery'], '80%')
        self.assertEqual(view['checks']['nvs'], '已锁定（临时态）')
        self.assertEqual(view['checks']['serial'], 'A123****0001')

    def test_event_refresh_flags_and_texts(self):
        # Refresh sets: availability includes closed; history excludes
        # history_clear_failed.
        for etype in ('preflight_ok', 'preflight_failed', 'undone', 'saved',
                      'history_restored', 'history_cleared', 'closed'):
            flags = P.apply_event(P.initial_state(), WorkflowEvent(etype, {}))
            self.assertIn('availability', flags, etype)
        for etype in ('preflight_ok', 'undone', 'saved', 'history_restored',
                      'history_cleared'):
            flags = P.apply_event(P.initial_state(), WorkflowEvent(etype, {}))
            self.assertIn('history', flags, etype)
        for etype in ('history_clear_failed', 'calibrated',
                      'operation_failed', 'ft_write_failed', 'notice',
                      'save_rejected'):
            flags = P.apply_event(P.initial_state(), WorkflowEvent(etype, {}))
            self.assertEqual(flags, set(), etype)

        state = P.initial_state()
        P.apply_event(state, WorkflowEvent('calibrated', {
            'kind': 'center', 'lacking': None}))
        self.assertEqual(state['status'], '中心校准已完成（临时生效）')
        self.assertEqual(state['center_result'], '中心校准已完成（临时生效）')
        P.apply_event(state, WorkflowEvent('calibrated', {
            'kind': 'four', 'lacking': None}))
        self.assertEqual(state['status'], '四步中心校准已完成（临时生效）')
        self.assertEqual(state['center_result'], '四步中心校准已完成（临时生效）')
        P.apply_event(state, WorkflowEvent('calibrated', {
            'kind': 'range', 'lacking': True}))
        self.assertEqual(state['status'], '外圈校准已完成（临时生效）')
        self.assertEqual(state['range_status'], '已完成（临时生效）')
        self.assertEqual(state['range_result'], '尚未转满一圈仍完成')
        P.apply_event(state, WorkflowEvent('calibrated', {
            'kind': 'range', 'lacking': False}))
        self.assertEqual(state['range_result'], '已完成')

        # Undo never clears sticky range labels.
        state['range_progress'] = '左 1/4 圈 · 覆盖 50% · 右 0/4 圈 · 覆盖 0% · 5s'
        state['range_warn'] = '提示'
        P.apply_event(state, WorkflowEvent('undone'))
        self.assertEqual(state['status'], '已撤销临时校准')
        self.assertEqual(state['range_status'], '已完成（临时生效）')
        self.assertEqual(state['range_result'], '已完成')
        self.assertEqual(state['range_progress'],
                         '左 1/4 圈 · 覆盖 50% · 右 0/4 圈 · 覆盖 0% · 5s')
        self.assertEqual(state['range_warn'], '提示')

    def test_save_operation_ft_write_rejections_notices(self):
        state = P.initial_state()
        flags = P.apply_event(state, WorkflowEvent('saved', {
            'result': {'success': True}, 'pending_reboot': False,
            'is_edge': False, 'history_error': None}))
        self.assertEqual(flags, {'availability', 'history'})
        self.assertEqual(state['status'], '已永久保存')
        self.assertEqual(state['save_result'], '已永久保存')
        self.assertTrue(state['clear_save_entry'])
        self.assertEqual(state['save_confirm_text'], '')

        state = P.initial_state()
        P.apply_event(state, WorkflowEvent('saved', {
            'result': {'success': True}, 'pending_reboot': False,
            'is_edge': True, 'history_error': 'disk'}))
        self.assertEqual(
            state['status'],
            '已永久保存；请拔掉 USB 等 10 秒再插上（Edge）（本机记录写入失败）')
        self.assertEqual(state['save_result'], state['status'])
        self.assertEqual(state['status'], state['save_result'])

        state = P.initial_state()
        P.apply_event(state, WorkflowEvent('saved', {
            'result': {'success': True}, 'pending_reboot': True,
            'is_edge': False, 'history_error': None}))
        self.assertEqual(
            state['status'],
            '已永久保存；请拔掉 USB 等 10 秒再插上（Edge）')

        state = P.initial_state()
        P.apply_event(state, WorkflowEvent('save_rejected',
                                           {'reason': 'battery'}))
        self.assertEqual(state['status'], '准备中…')
        self.assertEqual(state['save_result'], '电量低于 30%，充电后才能保存')
        P.apply_event(state, WorkflowEvent('save_rejected',
                                           {'reason': 'confirm'}))
        self.assertEqual(state['status'], '准备中…')
        self.assertEqual(state['save_result'], '请输入 SAVE 确认')

        P.apply_event(state, WorkflowEvent('operation_failed', {
            'exc': ValueError('bad')}))
        self.assertEqual(state['status'], '操作失败：bad')
        self.assertEqual(state['save_result'], 'bad')
        P.apply_event(state, WorkflowEvent('operation_failed', {
            'exc': ValueError('')}))
        self.assertEqual(state['status'], '操作失败：ValueError')

        # ft_write_failed updates only ft_error, not top/save result.
        state['status'] = 'keep'
        state['save_result'] = 'keep-save'
        P.apply_event(state, WorkflowEvent('ft_write_failed', {
            'exc': OSError('write fail')}))
        self.assertEqual(state['ft_error'], 'write fail')
        self.assertEqual(state['status'], 'keep')
        self.assertEqual(state['save_result'], 'keep-save')

        P.apply_event(state, WorkflowEvent('four_cancelled'))
        self.assertEqual(state['four_status'], '已取消四步并复位手柄内存')
        self.assertEqual(state['center_result'], '四步校准已取消')
        self.assertEqual(state['status'], '已取消四步校准')

        P.apply_event(state, WorkflowEvent('history_restored'))
        self.assertEqual(state['status'], '已恢复到内存（需永久保存）')
        self.assertTrue(state['goto_finetune'])
        P.apply_event(state, WorkflowEvent('history_cleared'))
        self.assertEqual(state['status'], '已清空非原始记录')
        P.apply_event(state, WorkflowEvent('history_clear_failed',
                                           {'message': 'io'}))
        self.assertEqual(state['status'], '清空失败: io')

        P.apply_event(state, WorkflowEvent('notice',
                                           {'code': 'center_not_still'}))
        self.assertEqual(state['center_result'],
                         '摇杆未松开：松开、静止后才可采样')
        P.apply_event(state, WorkflowEvent('notice',
                                           {'code': 'four_not_still'}))
        self.assertEqual(state['four_status'],
                         '摇杆未松开或未静止：松开后再采样')
        P.apply_event(state, WorkflowEvent('notice',
                                           {'code': 'four_cancel_pending'}))
        self.assertEqual(state['four_status'], '已取消四步；正在复位手柄内存…')
        P.apply_event(state, WorkflowEvent('notice',
                                           {'code': 'invalid_record'}))
        self.assertEqual(state['status'], '记录数值无效')
        P.apply_event(state, WorkflowEvent('notice',
                                           {'code': 'disconnected'}))
        self.assertEqual(state['status'], '手柄已断开，请重新连接后点重新预检')


class SnapshotRenderTests(unittest.TestCase):
    def test_ready_transition_snapshot_fills_checks_directly(self):
        state = P.initial_state()
        self.assertEqual(state['phase'], 'idle')
        view = _apply(state, snap(phase='ready', info=_info(),
                                  battery_pct=80))
        self.assertEqual(state['status'], '检查通过：可以校准（先临时生效）')
        self.assertEqual(view['checks']['model'],
                         'DualSense · Starlight Blue · BDM-030')
        self.assertEqual(view['checks']['genuine'], '是')
        self.assertEqual(view['checks']['fw'], 'Jan 29 2024')
        self.assertEqual(view['checks']['link'], 'USB 有线')
        self.assertEqual(view['checks']['battery'], '80%')
        self.assertEqual(view['checks']['nvs'], '已锁定（临时态）')
        self.assertEqual(view['checks']['serial'], 'A123****0001')

    def test_battery_row_matches_old_update_label(self):
        state = P.initial_state()
        # info present but no live battery tick: old window showed 读不到
        # even when info carried a battery percent.
        view = _apply(state, snap(info=_info(battery={'percent': 80}),
                                  battery_pct=None, battery_ok=False))
        self.assertEqual(view['checks']['battery'], '读不到')
        self.assertEqual(view['ft_battery'], '电量未知（永久保存需 ≥30%）')
        view = _apply(state, snap(info=_info(), battery_pct=28,
                                  battery_ok=False))
        self.assertEqual(view['checks']['battery'], '28%')
        self.assertEqual(view['ft_battery'],
                         '电量 28%（低于 30%，充电后才能永久保存）')
        # Without info the check row keeps its default '-'.
        state2 = P.initial_state()
        view2 = _apply(state2, snap(info=None, model=None, phase='idle'))
        self.assertEqual(view2['checks']['battery'], '-')

    def test_metrics_compare_and_battery(self):
        state = P.initial_state()
        view = _apply(state, snap(metrics=_metrics(drift=0.012, minv=0.965,
                                                   covered=30, ready=False),
                                  input_ok=True, both_still=True,
                                  battery_pct=25, battery_ok=False))
        self.assertEqual(view['drift'], '左 0.01 · 右 0.01')
        self.assertEqual(view['reach'],
                         '左 0.96 (30/36) · 右 0.96 (30/36)')
        self.assertEqual(view['ready'], '松手静止并转动摇杆以采集')
        self.assertEqual(view['still'], '松手静止：是（左右摇杆）')
        self.assertEqual(view['ft_battery'],
                         '电量 25%（低于 30%，充电后才能永久保存）')
        self.assertEqual(state['checks']['battery'], '25%')

        view = _apply(state, snap(metrics=_metrics(ready=False),
                                  input_ok=False, both_still=False,
                                  battery_pct=None, battery_ok=False))
        self.assertEqual(view['ready'], '等待手柄输入…')
        self.assertEqual(view['still'], '松手静止：否（左右摇杆）')
        self.assertEqual(view['ft_battery'], '电量未知（永久保存需 ≥30%）')

        view = _apply(state, snap(battery_pct=45, battery_ok=True))
        self.assertEqual(view['ft_battery'], '电量 45%（可保存）')

        # Compare labels update on record/calibrated transitions.
        state = P.initial_state()
        _apply(state, snap())
        self.assertEqual(state['compare'], '-')
        before = {'L': {'drift': 0.02, 'min': 0.96},
                  'R': {'drift': 0.03, 'min': 0.97}}
        view = _apply(state, snap(before=before))
        self.assertEqual(view['compare'],
                         '已记录校准前：中心 左0.02 右0.03')
        after = {'L': {'drift': 0.02, 'min': 0.96},
                 'R': {'drift': 0.02, 'min': 0.96}}
        view = _apply(state, snap(before=before, after=after))
        self.assertEqual(
            view['compare'],
            '左中心 0.02→0.02；左外圈 0.96→0.96；右中心 0.03→0.02；'
            '右外圈 0.97→0.96 · 正常')

    def test_finetune_rows_status_hint_and_active_stick(self):
        state = P.initial_state()
        values = [1005] + [1000] * 11
        view = _apply(state, snap(
            model=_model(values=values, saved=[1000] * 12,
                         start=[1000] * 12, can_undo=True, dirty=True),
            mode='center', step=10, ft_error='', input_ok=True,
            page_active=True, active_stick='right', both_still=True))
        self.assertEqual(view['ft_rows'][0], '1005 (+5)')
        self.assertEqual(view['ft_rows'][1], '1000')
        self.assertEqual(view['ft_status'],
                         '未保存 · 上限 65535 · 步长 10')
        self.assertEqual(view['ft_hint'],
                         '移动摇杆选择一侧，松开后用十字键/方向键调中心')
        self.assertEqual(view['ft_active'], '当前联动：右摇杆 · 中心')

        view = _apply(state, snap(
            model=_model(values=values, saved=values, can_undo=False,
                         dirty=False),
            mode='circularity', step=50, ft_error='boom', input_ok=True,
            page_active=True, active_stick='left', both_still=False))
        self.assertEqual(view['ft_status'],
                         '写入失败：boom · 上限 65535 · 步长 50')
        self.assertEqual(view['ft_hint'],
                         '把摇杆推向要调的边缘，用十字键朝外/朝内调')
        self.assertEqual(view['ft_active'], '当前联动：左摇杆 · 边界')

        # ft_active is sticky while guards fail or input is unavailable.
        _apply(state, snap(model=_model(), input_ok=False, page_active=True,
                          active_stick='right', mode='center'))
        view = _apply(state, snap(model=_model(), input_ok=True,
                                  page_active=True, active_stick='right',
                                  mode='center', busy=True))
        self.assertEqual(view['ft_active'], '当前联动：左摇杆 · 边界')
        view = _apply(state, snap(model=None, info=None, input_ok=True,
                                  page_active=False))
        self.assertEqual(view['ft_status'], '微调不可用')
        self.assertEqual(view['ft_hint'],
                         '移动摇杆选择一侧，松开后用十字键/方向键调中心')
        self.assertEqual(view['ft_rows'], ['-'] * 12)

    def test_four_prompt_transitions_and_sticky_results(self):
        state = P.initial_state()
        view = _apply(state, snap(four_active=True, four_idx=0,
                                  both_still=False))
        self.assertEqual(
            view['four_status'],
            '第 1/4 步：把两个摇杆推到左上角，再松开 · 等待松开静止…')
        # Still changes without a transition do not refresh the prompt.
        view = _apply(state, snap(four_active=True, four_idx=0,
                                  both_still=True))
        self.assertEqual(
            view['four_status'],
            '第 1/4 步：把两个摇杆推到左上角，再松开 · 等待松开静止…')
        view = _apply(state, snap(four_active=True, four_idx=1,
                                  both_still=True))
        self.assertEqual(
            view['four_status'],
            '第 2/4 步：把两个摇杆推到右上角，再松开 · 已静止')
        view = _apply(state, snap(four_active=True, four_idx=3,
                                  both_still=False))
        self.assertEqual(
            view['four_status'],
            '第 4/4 步：把两个摇杆推到右下角，再松开 · 等待松开静止…')
        # Completion hides four but keeps the last step prompt sticky.
        view = _apply(state, snap(four_active=False, four_idx=0,
                                  both_still=False))
        self.assertEqual(
            view['four_status'],
            '第 4/4 步：把两个摇杆推到右下角，再松开 · 等待松开静止…')

    def test_range_progress_warning_and_sticky_labels(self):
        state = P.initial_state()
        raw = {
            'circles': {'L': 1, 'R': 0},
            'cover': {'L': 1.0, 'R': 0.5},
            'lacking': ['R'],
            'elapsed': 5.4,
        }
        view = _apply(state, snap(
            range_active=True, range_can_finish=False, range_raw=raw))
        self.assertEqual(view['range_status'],
                         '进行中：两个摇杆推到底，慢慢转圈（各 4 圈）')
        self.assertEqual(view['range_result'], '-')
        self.assertEqual(
            view['range_progress'],
            '左 1/4 圈 · 覆盖 100% · 右 0/4 圈 · 覆盖 50% · 5s')
        self.assertEqual(view['range_warn'],
                         '每个摇杆转满 4 圈，或 15 秒后提前完成')

        raw2 = dict(raw, elapsed=16.0)
        view = _apply(state, snap(
            range_active=True, range_can_finish=True, range_raw=raw2))
        self.assertEqual(
            view['range_warn'], '右摇杆还没转满一圈：现在完成读数可能不准')
        raw3 = {
            'circles': {'L': 4, 'R': 4},
            'cover': {'L': 1.0, 'R': 1.0},
            'lacking': [],
            'elapsed': 20.0,
        }
        view = _apply(state, snap(
            range_active=True, range_can_finish=True, range_raw=raw3))
        self.assertEqual(view['range_warn'], '已满足完成条件（4 圈）')

        P.apply_event(state, WorkflowEvent('calibrated', {
            'kind': 'range', 'lacking': True}))
        view = _apply(state, snap(
            range_active=False, range_raw=None, temp_active=True))
        self.assertEqual(view['range_status'], '已完成（临时生效）')
        self.assertEqual(view['range_result'], '尚未转满一圈仍完成')
        # Undo leaves range progress/warning/status/result untouched.
        P.apply_event(state, WorkflowEvent('undone'))
        view = _apply(state, snap(range_active=False, range_raw=None))
        self.assertEqual(view['range_status'], '已完成（临时生效）')
        self.assertEqual(view['range_result'], '尚未转满一圈仍完成')
        self.assertEqual(
            view['range_progress'],
            '左 4/4 圈 · 覆盖 100% · 右 4/4 圈 · 覆盖 100% · 20s')
        self.assertEqual(view['range_warn'], '已满足完成条件（4 圈）')


class HistoryAndButtonTests(unittest.TestCase):
    def _view(self):
        return {
            'available': True,
            'key': 'A12305TEST000001',
            'entry': {
                'original': {'ts': 1.0, 'values': [1000] * 12,
                             'note': ''},
                'entries': [
                    {'id': 'ft1', 'ts': 2.0, 'type': 'finetune',
                     'values': [1111] * 12, 'saved': False},
                    {'id': 'save1', 'ts': 3.0, 'type': 'save',
                     'values': [2000] * 12, 'saved': True},
                    {'id': 'rec1', 'ts': 4.0, 'type': 'record',
                     'values': [1500] * 12, 'saved': False},
                ],
            },
            'entries': [
                {'id': 'rec1', 'ts': 4.0, 'type': 'record',
                 'values': [1500] * 12, 'saved': False},
                {'id': 'save1', 'ts': 3.0, 'type': 'save',
                 'values': [2000] * 12, 'saved': True},
            ],
        }

    def test_history_rows_note_and_dynamic_enable(self):
        state = P.initial_state()
        view = _apply(state, snap(history_state='ready'))
        P.apply_history_view(state, self._view(), snap(history_state='ready'))
        rendered = P.render_state(state)
        self.assertEqual(
            rendered['history_note'],
            '控制器 0001 · 原始记录与历史')
        rows = rendered['history_rows']
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]['title'], '原始记录（不可删）')
        self.assertEqual(rows[0]['button'], '恢复原始')
        self.assertTrue(rows[0]['enabled'])
        self.assertEqual(rows[1]['values'], [1500] * 12)
        self.assertEqual(rows[1]['button'], '恢复')
        self.assertIn('record', rows[1]['title'])
        self.assertIn('记录', rows[1]['title'])
        self.assertIn('save', rows[2]['title'])
        self.assertIn('保存', rows[2]['title'])
        self.assertEqual(rows[1]['subtitle'],
                         ' '.join(str(v) for v in [1500] * 12))

        # Global busy/auto/writing/closed/disconnected disable and restore.
        for change in (
                {'busy': True}, {'auto_running': True},
                {'ft_writing': True}, {'closed': True},
                {'connected': False}):
            s = snap(history_state='ready', **change)
            P.apply_snapshot(state, s)
            rendered = P.render_state(state)
            self.assertFalse(any(r['enabled']
                                 for r in rendered['history_rows']), change)
            self.assertFalse(rendered['buttons']['btn_history_restore'])
        P.apply_snapshot(state, snap(history_state='ready'))
        rendered = P.render_state(state)
        self.assertTrue(all(r['enabled'] for r in rendered['history_rows']))
        # Model/info missing disables restore buttons but not note/rows.
        P.apply_snapshot(state, snap(history_state='ready', model=None))
        rendered = P.render_state(state)
        self.assertFalse(any(r['enabled'] for r in rendered['history_rows']))

        state2 = P.initial_state()
        P.apply_snapshot(state2, snap(history_state='unavailable'))
        self.assertEqual(P.render_state(state2)['history_note'], '无历史存储')
        P.apply_snapshot(state2, snap(history_state='no_serial'))
        self.assertEqual(P.render_state(state2)['history_note'],
                         '无序列号：不保存微调记录')
        P.apply_snapshot(state2, snap(history_state='empty'))
        self.assertEqual(P.render_state(state2)['history_note'], '暂无记录')

    def test_history_note_sticky_uninitialized(self):
        state = P.initial_state()
        P.apply_snapshot(state, snap(history_state='ready'))
        P.apply_history_view(state, self._view(), snap(history_state='ready'))
        self.assertEqual(P.render_state(state)['history_note'],
                         '控制器 0001 · 原始记录与历史')
        P.apply_snapshot(state, snap(history_state='uninitialized'))
        self.assertEqual(P.render_state(state)['history_note'],
                         '控制器 0001 · 原始记录与历史')

    def test_button_rules_mirror_old_window(self):
        state = P.initial_state()
        # Preflight failed/no info: most buttons disabled, retry enabled.
        view = _apply(state, snap(phase='error', preflight_error='x',
                                  info=None, model=None))
        self.assertTrue(view['buttons']['btn_retry'])
        for name in ('btn_quick', 'btn_quick_force', 'btn_four',
                     'btn_record_before', 'btn_undo_temp'):
            self.assertFalse(view['buttons'][name], name)

        ready = snap(both_still=True, both_ready=True,
                     metrics=_metrics(ready=True))
        view = _apply(state, ready)
        b = view['buttons']
        self.assertTrue(b['btn_retry'])
        self.assertTrue(b['btn_record_before'])
        self.assertTrue(b['btn_record_after'])
        self.assertTrue(b['btn_quick'])
        self.assertFalse(b['btn_quick_force'])
        self.assertTrue(b['btn_four'])
        self.assertTrue(b['btn_range_start'])
        self.assertFalse(b['btn_range_finish'])
        self.assertFalse(b['btn_four_sample'])
        self.assertFalse(b['btn_four_cancel'])
        self.assertFalse(b['btn_undo_temp'])
        self.assertFalse(b['btn_undo_temp_ft'])
        self.assertFalse(b['btn_ft_save'])

        view = _apply(state, snap(both_still=False))
        b = view['buttons']
        self.assertFalse(b['btn_quick'])
        self.assertTrue(b['btn_quick_force'])
        # Method layer lets range_start start even while four active, but the
        # presenter button mirrors old disabled rule.
        view = _apply(state, snap(four_active=True, four_idx=1,
                                  both_still=True))
        b = view['buttons']
        self.assertFalse(b['btn_four'])
        self.assertFalse(b['btn_range_start'])
        self.assertTrue(b['btn_four_sample'])
        self.assertTrue(b['btn_four_cancel'])
        self.assertFalse(b['btn_quick'])
        self.assertFalse(b['btn_quick_force'])
        view = _apply(state, snap(range_active=True, range_can_finish=True))
        b = view['buttons']
        self.assertFalse(b['btn_range_start'])
        self.assertTrue(b['btn_range_finish'])
        self.assertFalse(b['btn_four'])
        self.assertTrue(b['btn_undo_temp'])
        self.assertFalse(b['btn_undo_temp_ft'])

        model = _model(values=[1005] + [1000] * 11, saved=[1000] * 12,
                       start=[1000] * 12, can_undo=True, can_redo=True,
                       dirty=True)
        view = _apply(state, snap(
            model=model, temp_active=True, battery_pct=30, battery_ok=True,
            save_confirm_text='SAVE'))
        b = view['buttons']
        self.assertTrue(b['btn_undo_temp'])
        self.assertTrue(b['btn_undo_temp_ft'])
        self.assertTrue(b['btn_ft_undo'])
        self.assertTrue(b['btn_ft_redo'])
        self.assertTrue(b['btn_ft_start'])
        self.assertTrue(b['btn_ft_saved'])
        self.assertTrue(b['btn_ft_save'])
        self.assertTrue(b['btn_ft_nudge'])
        self.assertTrue(b['btn_history_clear'])

        # Save button gating: battery, writing, auto, debounce, pending,
        # confirm, busy, disconnected, closed.
        base_save = dict(
            model=_model(dirty=True, can_undo=True, can_redo=True),
            temp_active=True, battery_pct=30, battery_ok=True,
            save_confirm_text='SAVE')
        for change, expected in (
                ({'battery_ok': False}, False),
                ({'ft_writing': True}, False),
                ({'auto_running': True}, False),
                ({'debounce_scheduled': True}, False),
                ({'ft_pending': True}, False),
                ({'save_confirm_text': ''}, False),
                ({'save_confirm_text': 'SAVE'}, True),
        ):
            kw = dict(base_save)
            kw.update(change)
            view = _apply(state, snap(**kw))
            self.assertEqual(view['buttons']['btn_ft_save'], expected,
                             change)
        view = _apply(state, snap(battery_ok=True, save_confirm_text='SAVE',
                                  busy=True))
        self.assertFalse(view['buttons']['btn_ft_save'])
        self.assertFalse(view['buttons']['btn_retry'])
        view = _apply(state, snap(battery_ok=True, save_confirm_text='SAVE',
                                  connected=False))
        self.assertTrue(view['buttons']['btn_retry'])
        self.assertFalse(view['buttons']['btn_ft_save'])
        self.assertFalse(view['buttons']['btn_record_before'])
        view = _apply(state, snap(closed=True))
        self.assertFalse(view['buttons']['btn_retry'])


if __name__ == '__main__':
    unittest.main()
