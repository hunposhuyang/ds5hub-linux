"""Pure calibration window presenter (no GTK/gi imports).

All Chinese copy, sticky label state and button enable rules formerly embedded
in ``ui/calibration_window.py`` live here.  The window only forwards commands
and renders the dict returned by :func:`render_state`.
"""
from __future__ import annotations

import copy
from datetime import datetime

from ds5.calibrate import MIN_SAVE_BATTERY
from ds5.calibration_workflow import (
    AVAILABILITY_REFRESH_EVENTS as _AVAILABILITY_EVENTS,
    HISTORY_REFRESH_EVENTS as _HISTORY_EVENTS,
)

CHECK_KEYS = ('model', 'genuine', 'fw', 'link', 'battery', 'nvs', 'serial')
FT_COUNT = 12


def _clip(text, limit=64):
    text = str(text or '')
    return text if len(text) <= limit else text[:limit - 1] + '…'


def _fmt_metric(value):
    return f'{value:.2f}' if isinstance(value, (int, float)) else '-'


def _deep_equal(left, right):
    return left == right


def initial_state():
    """Initial presenter state mirroring the freshly built widgets."""
    return {
        'status': '准备中…',
        'checks': {key: '-' for key in CHECK_KEYS},
        'drift': '-',
        'reach': '-',
        'ready': '松手并转动摇杆完成测量。',
        'still': '-',
        'compare': '-',
        'center_result': '-',
        'four_status': '未开始',
        'range_status': '未开始',
        'range_progress': '-',
        'range_warn': '15 秒后可提前完成。',
        'range_result': '-',
        'ft_status': '加载中…',
        'ft_hint': '-',
        'ft_active': '手柄/键盘联动',
        'ft_rows': ['-'] * FT_COUNT,
        'ft_battery': '读取中…',
        'save_result': '-',
        'history_note': '尚无记录',
        'history_rows': [],
        'history_key': '',
        'snapshot': None,
        'model': None,
        'info': None,
        'phase': 'idle',
        'preflight_error': None,
        'availability': None,
        'ft_error': '',
        'save_confirm_text': '',
        'history_state': 'uninitialized',
        'step': 5,
        'mode': 'center',
        'temp_active': False,
        'goto_finetune': False,
        'clear_save_entry': False,
        '_prev_four_active': False,
        '_prev_four_idx': 0,
        '_prev_range_active': False,
        '_prev_before': None,
        '_prev_after': None,
        '_prev_battery_pct': None,
    }


def _event_payload(event, key, default=None):
    payload = getattr(event, 'payload', None)
    if isinstance(payload, dict) and key in payload:
        return payload[key]
    return getattr(event, key, default)


def _event_type(event):
    etype = getattr(event, 'type', None)
    if etype is None:
        etype = getattr(event, 'name', None)
    return str(etype or '')


class _RefreshFlags(set):
    """Set of refresh names that also supports dict-style lookups."""

    def __getitem__(self, key):
        return key in self

    def get(self, key, default=None):
        return key in self


def _event_refresh_flags(etype):
    flags = _RefreshFlags()
    if etype in _AVAILABILITY_EVENTS:
        flags.add('availability')
    if etype in _HISTORY_EVENTS:
        flags.add('history')
    return flags


def _exc_message(exc):
    try:
        return str(exc)
    except Exception:
        return type(exc).__name__


def _check_rows_for_info(info, battery_pct=None):
    model = 'DualSense Edge' if info.get('is_edge') else 'DualSense'
    if info.get('color'):
        model += f" · {info.get('color')}"
    board = info.get('board')
    if board and board != 'Unknown' and not str(board).startswith('Unknown'):
        model += f' · {board}'
    genuine = ('是' if info.get('genuine', True)
               else f"疑似仿冒（{info.get('clone_reason')}）")
    fw = info.get('firmware_date') or '-'
    if info.get('old_firmware'):
        fw += ' · 过旧'
    bat = info.get('battery') or {}
    bat_pct = bat.get('percent') if isinstance(bat, dict) else None
    if bat_pct is None:
        bat_pct = battery_pct
    battery = f'{bat_pct}%' if bat_pct is not None else '读不到'
    nvs = info.get('nvs') or {}
    status = nvs.get('status') if isinstance(nvs, dict) else None
    nvs_text = {
        'locked': '已锁定（临时态）',
        'unlocked': '未锁定',
        'pending_reboot': '待重启',
        'unknown': '未知',
    }.get(status, status or '-')
    serial = info.get('serial') or ''
    if len(serial) > 8:
        serial = serial[:4] + '****' + serial[-4:]
    serial = serial or '（无序列号）'
    return {
        'model': _clip(model),
        'genuine': _clip(genuine),
        'fw': _clip(fw),
        'link': 'USB 有线',
        'battery': _clip(battery),
        'nvs': _clip(nvs_text),
        'serial': serial,
    }


def _compare_text(before, after):
    if not before and not after:
        return '记录校准前/后读数以对比'
    if before and not after:
        def fmt(value):
            return f'{value:.2f}' if isinstance(value, (int, float)) else '-'
        left = before.get('L') or {}
        right = before.get('R') or {}
        return _clip(
            f"已记录校准前：中心 左{fmt(left.get('drift'))}"
            f" 右{fmt(right.get('drift'))}")
    parts = []
    for side, name in (('L', '左'), ('R', '右')):
        b = (before or {}).get(side) or {}
        a = (after or {}).get(side) or {}
        bd = b.get('drift')
        ad = a.get('drift')
        bm = b.get('min')
        am = a.get('min')
        if bd is not None and ad is not None:
            parts.append(f'{name}中心 {bd:.2f}→{ad:.2f}')
        if bm is not None and am is not None:
            parts.append(f'{name}外圈 {bm:.2f}→{am:.2f}')
    ok = all(
        (((after or {}).get(side) or {}).get('drift') or 0) <= 0.10
        and (((after or {}).get(side) or {}).get('min') or 0) >= 0.95
        for side in ('L', 'R'))
    return _clip('；'.join(parts) + (' · 正常' if ok else ' · 仍有偏差'))


def _metrics_texts(snap):
    metrics = snap.metrics or {}
    left = metrics.get('L') or {}
    right = metrics.get('R') or {}
    drift = _clip(
        f'左 {_fmt_metric(left.get("drift"))} · '
        f'右 {_fmt_metric(right.get("drift"))}')
    reach = _clip(
        f'左 {_fmt_metric(left.get("min"))} ({left.get("covered", 0)}/36) · '
        f'右 {_fmt_metric(right.get("min"))} ({right.get("covered", 0)}/36)')
    ready_sides = []
    if left.get('ready'):
        ready_sides.append('左')
    if right.get('ready'):
        ready_sides.append('右')
    ready = ('已测好：' + '、'.join(ready_sides) if ready_sides
             else '松手静止并转动摇杆以采集')
    if not snap.input_ok:
        ready = '等待手柄输入…'
    still = '是' if snap.both_still else '否'
    return {
        'drift': drift,
        'reach': reach,
        'ready': _clip(ready),
        'still': _clip(f'松手静止：{still}（左右摇杆）'),
    }


def _ft_rows_texts(model):
    if model is None:
        return ['-'] * FT_COUNT
    values = list(model.get('values') or [])
    saved = list(model.get('saved') or [])
    rows = []
    for i in range(FT_COUNT):
        if i >= len(values):
            rows.append('-')
            continue
        value = values[i]
        saved_value = saved[i] if i < len(saved) else value
        diff = value - saved_value
        text = f'{value}' + (f' ({diff:+d})' if diff else '')
        rows.append(text)
    return rows


def _history_row_enabled(snap):
    if snap is None:
        return False
    return snap.model is not None and snap.info is not None


def _button_allowed(snap, rule, *, retry=False):
    if snap is None:
        return False
    busy = (bool(snap.busy) or bool(snap.closed)
            or bool(snap.auto_running) or bool(snap.ft_writing))
    if busy:
        return False
    if not (bool(snap.connected) or retry):
        return False
    try:
        return bool(rule())
    except Exception:
        return False


def _button_rules(snap):
    model = snap.model
    dirty = bool(model and model.get('dirty'))
    info = snap.info
    model_dirty = dirty
    can_undo = bool(model and model.get('can_undo'))
    can_redo = bool(model and model.get('can_redo'))
    at_start = bool(model and model.get('values') != model.get('start'))
    at_saved = bool(model and model.get('values') != model.get('saved'))
    return {
        'btn_retry': (
            lambda: not snap.busy and not snap.closed, True),
        'btn_record_before': (
            lambda: snap.both_ready and info is not None, False),
        'btn_record_after': (
            lambda: snap.both_ready and info is not None, False),
        'btn_undo_temp': (
            lambda: info is not None and (
                snap.temp_active or (model is not None and model_dirty)
                or snap.range_active), False),
        'btn_undo_temp_ft': (
            lambda: info is not None and (
                snap.temp_active or (model is not None and model_dirty)), False),
        'btn_quick': (
            lambda: (info is not None and not snap.four_active
                     and snap.both_still), False),
        'btn_quick_force': (
            lambda: (info is not None and not snap.four_active
                     and not snap.both_still), False),
        'btn_four': (
            lambda: (info is not None and not snap.four_active
                     and not snap.range_active), False),
        'btn_four_sample': (
            lambda: (info is not None and snap.four_active
                     and snap.both_still), False),
        'btn_four_cancel': (
            lambda: snap.four_active, False),
        'btn_range_start': (
            lambda: (info is not None and not snap.range_active
                     and not snap.four_active), False),
        'btn_range_finish': (
            lambda: (info is not None and snap.range_active
                     and snap.range_can_finish), False),
        'btn_ft_nudge': (
            lambda: model is not None and info is not None, False),
        'btn_ft_undo': (
            lambda: model is not None and can_undo, False),
        'btn_ft_redo': (
            lambda: model is not None and can_redo, False),
        'btn_ft_start': (
            lambda: model is not None and at_start, False),
        'btn_ft_saved': (
            lambda: model is not None and at_saved, False),
        'btn_ft_save': (
            lambda: (info is not None and model is not None
                     and snap.battery_ok and not snap.ft_writing
                     and not snap.auto_running
                     and not snap.debounce_scheduled
                     and not snap.ft_pending
                     and snap.save_confirm_text == 'SAVE'), False),
        'btn_history_clear': (
            lambda: info is not None and bool(
                str((info or {}).get('serial') or '').strip()), False),
    }


def _recompute_history_enabled(state, snap):
    rows = state.get('history_rows') or []
    allowed = _history_row_enabled(snap) and _button_allowed(
        snap, lambda: True)
    for row in rows:
        if isinstance(row, dict):
            row['enabled'] = bool(allowed and row.get('rule') == 'restore')
    return rows


def apply_event(state, event):
    """Apply an event to *state*; return set of projection refresh flags."""
    etype = _event_type(event)
    flags = _event_refresh_flags(etype)
    if etype == 'preflight_ok':
        state['status'] = '检查通过：可以校准（先临时生效）'
        state['preflight_error'] = None
        state['phase'] = 'ready'
    elif etype == 'preflight_failed':
        exc = _event_payload(event, 'exc')
        msg = _exc_message(exc) if exc is not None else ''
        state['status'] = f'不可校准：{msg}'
        state['preflight_error'] = msg
        state['phase'] = 'error'
        state['checks'] = {key: '-' for key in CHECK_KEYS}
        avail = state.get('availability') or {}
        link_msg = avail.get('message') if isinstance(avail, dict) else None
        state['checks']['link'] = _clip(link_msg or '不可用')
    elif etype == 'calibrated':
        kind = _event_payload(event, 'kind')
        lacking = _event_payload(event, 'lacking')
        messages = {
            'center': '中心校准已完成（临时生效）',
            'four': '四步中心校准已完成（临时生效）',
            'range': '外圈校准已完成（临时生效）',
        }
        msg = messages.get(kind, '')
        if msg:
            state['status'] = msg
            state['center_result'] = _clip(msg)
        if kind == 'range':
            state['range_status'] = '已完成（临时生效）'
            state['range_result'] = '尚未转满一圈仍完成' if lacking else '已完成'
    elif etype == 'undone':
        state['status'] = '已撤销临时校准'
    elif etype == 'saved':
        result = _event_payload(event, 'result')
        pending = bool(_event_payload(event, 'pending_reboot'))
        is_edge = bool(_event_payload(event, 'is_edge'))
        history_error = _event_payload(event, 'history_error')
        msg = '已永久保存'
        if pending or is_edge:
            msg = '已永久保存；请拔掉 USB 等 10 秒再插上（Edge）'
        if history_error:
            msg += '（本机记录写入失败）'
        state['status'] = msg
        state['save_result'] = _clip(msg)
        state['clear_save_entry'] = True
        state['save_confirm_text'] = ''
    elif etype == 'operation_failed':
        exc = _event_payload(event, 'exc')
        msg = _exc_message(exc)
        if not msg and exc is not None:
            msg = type(exc).__name__
        state['status'] = f'操作失败：{msg}'
        state['save_result'] = _clip(msg)
    elif etype == 'ft_write_failed':
        exc = _event_payload(event, 'exc')
        msg = _exc_message(exc)
        if not msg and exc is not None:
            msg = type(exc).__name__
        state['ft_error'] = msg
    elif etype == 'four_cancelled':
        state['four_status'] = '已取消四步并复位手柄内存'
        state['center_result'] = '四步校准已取消'
        state['status'] = '已取消四步校准'
    elif etype == 'history_restored':
        state['status'] = '已恢复到内存（需永久保存）'
        state['goto_finetune'] = True
    elif etype == 'history_cleared':
        state['status'] = '已清空非原始记录'
    elif etype == 'history_clear_failed':
        message = _event_payload(event, 'message')
        state['status'] = f'清空失败: {message}'
    elif etype == 'save_rejected':
        reason = (_event_payload(event, 'reason')
                  or _event_payload(event, 'code'))
        if reason == 'battery':
            state['save_result'] = '电量低于 30%，充电后才能保存'
        else:
            state['save_result'] = '请输入 SAVE 确认'
    elif etype == 'notice':
        code = _event_payload(event, 'code')
        if code == 'center_not_still':
            state['center_result'] = '摇杆未松开：松开、静止后才可采样'
        elif code == 'four_not_still':
            state['four_status'] = '摇杆未松开或未静止：松开后再采样'
        elif code == 'four_cancel_pending':
            state['four_status'] = '已取消四步；正在复位手柄内存…'
        elif code == 'invalid_record':
            state['status'] = '记录数值无效'
        elif code == 'disconnected':
            state['status'] = '手柄已断开，请重新连接后点重新预检'
    return flags


def apply_snapshot(state, snap):
    """Update presenter state from the latest workflow snapshot."""
    if snap is None:
        return
    prev_phase = state.get('phase')
    state['snapshot'] = snap
    state['model'] = snap.model
    state['info'] = snap.info
    state['phase'] = snap.phase
    state['preflight_error'] = snap.preflight_error
    state['availability'] = snap.availability
    state['ft_error'] = snap.ft_error
    state['save_confirm_text'] = snap.save_confirm_text
    state['history_state'] = snap.history_state
    state['step'] = snap.step
    state['mode'] = snap.mode
    state['temp_active'] = snap.temp_active

    if snap.phase == 'preflighting':
        state['status'] = '正在读取手柄信息…'
        state['checks'] = {key: '…' for key in CHECK_KEYS}
    elif snap.phase == 'error' and snap.preflight_error is not None:
        if not state.get('status', '').startswith('不可校准：'):
            state['status'] = f'不可校准：{snap.preflight_error}'
        state['checks'] = {key: '-' for key in CHECK_KEYS}
        avail = snap.availability if isinstance(snap.availability, dict) else {}
        state['checks']['link'] = _clip(avail.get('message') or '不可用')
    elif snap.info is not None and snap.phase not in ('preflighting', 'error'):
        state['checks'] = _check_rows_for_info(snap.info, snap.battery_pct)
    if snap.phase == 'ready' and prev_phase != 'ready':
        if state.get('status') in ('', '准备中…', '正在读取手柄信息…'):
            state['status'] = '检查通过：可以校准（先临时生效）'

    state.update(_metrics_texts(snap))

    # Compare text is sticky and only refreshes when before/after changed
    # outside a preflight reset (old window cleared data silently).
    prev_b = state.get('_prev_before')
    prev_a = state.get('_prev_after')
    changed = (not _deep_equal(snap.before, prev_b)
               or not _deep_equal(snap.after, prev_a))
    if snap.phase != 'preflighting' and changed:
        state['compare'] = _compare_text(snap.before, snap.after)
    state['_prev_before'] = copy.deepcopy(snap.before)
    state['_prev_after'] = copy.deepcopy(snap.after)

    state['ft_rows'] = _ft_rows_texts(snap.model)
    if snap.model is None:
        state['ft_status'] = '微调不可用'
    else:
        sync_state = '未保存' if snap.model.get('dirty') else '已同步'
        if snap.ft_error:
            sync_state = f'写入失败：{snap.ft_error}'
        state['ft_status'] = _clip(
            f'{sync_state} · 上限 {snap.model.get("max_value")} · '
            f'步长 {snap.step}')
        if snap.mode == 'center':
            hint = '移动摇杆选择一侧，松开后用十字键/方向键调中心'
        else:
            hint = '把摇杆推向要调的边缘，用十字键朝外/朝内调'
        state['ft_hint'] = _clip(hint)
    if (snap.model is not None and snap.info is not None
            and not snap.busy and not snap.ft_writing
            and not snap.auto_running and snap.input_ok
            and snap.page_active):
        stick = '左' if snap.active_stick == 'left' else '右'
        mode = '中心' if snap.mode == 'center' else '边界'
        state['ft_active'] = _clip(f'当前联动：{stick}摇杆 · {mode}')

    prev_active = bool(state.get('_prev_four_active', False))
    prev_idx = int(state.get('_prev_four_idx', 0))
    if snap.four_active and (not prev_active or snap.four_idx != prev_idx):
        idx = max(0, min(3, int(snap.four_idx)))
        corners = ('左上角', '右上角', '左下角', '右下角')
        still = '已静止' if snap.both_still else '等待松开静止…'
        state['four_status'] = _clip(
            f'第 {idx + 1}/4 步：把两个摇杆推到{corners[idx]}，再松开 · {still}')
    state['_prev_four_active'] = bool(snap.four_active)
    state['_prev_four_idx'] = int(snap.four_idx)

    prev_range = bool(state.get('_prev_range_active', False))
    if snap.range_active and not prev_range:
        state['range_status'] = '进行中：两个摇杆推到底，慢慢转圈（各 4 圈）'
        state['range_result'] = '-'
    if snap.range_active and snap.range_raw is not None:
        raw = snap.range_raw
        circles = raw.get('circles') or {}
        cover = raw.get('cover') or {}
        elapsed = float(raw.get('elapsed', 0.0))
        parts = []
        for side, name in (('L', '左'), ('R', '右')):
            parts.append(
                f'{name} {int(circles.get(side, 0))}/4 圈 · 覆盖 '
                f'{float(cover.get(side, 0.0)) * 100:.0f}%')
        state['range_progress'] = _clip(
            ' · '.join(parts) + f' · {elapsed:.0f}s')
        if snap.range_can_finish:
            lacking = raw.get('lacking') or []
            if lacking:
                names = '、'.join(
                    '左摇杆' if s == 'L' else '右摇杆' for s in lacking)
                state['range_warn'] = _clip(
                    f'{names}还没转满一圈：现在完成读数可能不准')
            else:
                state['range_warn'] = '已满足完成条件（4 圈）'
        else:
            state['range_warn'] = '每个摇杆转满 4 圈，或 15 秒后提前完成'
    state['_prev_range_active'] = bool(snap.range_active)

    pct = snap.battery_pct
    try:
        low = pct is not None and pct < MIN_SAVE_BATTERY
    except Exception:
        low = False
        pct = None
    if pct is None:
        text = '电量未知（永久保存需 ≥30%）'
    elif low:
        text = f'电量 {pct}%（低于 30%，充电后才能永久保存）'
    else:
        text = f'电量 {pct}%（可保存）'
    state['ft_battery'] = _clip(text)
    if snap.info is not None:
        state['checks']['battery'] = (
            f'{snap.battery_pct}%' if snap.battery_pct is not None
            else '读不到')
    _recompute_history_enabled(state, snap)


def apply_history_view(state, view, snap=None):
    """Store history row descriptors/rules from a HistoryView."""
    if not isinstance(view, dict):
        view = {}
    state['history_key'] = view.get('key') or ''
    rows = []
    entry = view.get('entry')
    if isinstance(entry, dict):
        original = entry.get('original')
        if original:
            vals = list(original.get('values') or [])
            rows.append({
                'title': '原始记录（不可删）',
                'subtitle': _clip(' '.join(str(v) for v in vals), 64),
                'values': vals,
                'kind': 'original',
                'button': '恢复原始',
                'rule': 'restore',
                'enabled': False,
            })
    for item in view.get('entries') or []:
        if not isinstance(item, dict) or item.get('type') == 'finetune':
            continue
        device = '保存' if item.get('saved') else '记录'
        ts = item.get('ts')
        try:
            when = datetime.fromtimestamp(float(ts)).strftime('%m-%d %H:%M')
        except Exception:
            when = '-'
        vals = list(item.get('values') or [])
        rows.append({
            'title': f"{when} · {item.get('type') or '记录'} · {device}",
            'subtitle': _clip(' '.join(str(v) for v in vals), 64),
            'values': vals,
            'kind': 'entry',
            'button': '恢复',
            'rule': 'restore',
            'enabled': False,
        })
    state['history_rows'] = rows
    target = snap if snap is not None else state.get('snapshot')
    _recompute_history_enabled(state, target)


def _history_note(state, snap):
    hs = (snap.history_state if snap is not None
          else state.get('history_state', 'uninitialized'))
    if hs == 'unavailable':
        return '无历史存储'
    if hs == 'no_serial':
        return '无序列号：不保存微调记录'
    if hs == 'empty':
        return '暂无记录'
    if hs == 'ready':
        key = state.get('history_key') or ''
        if not key and snap is not None and isinstance(snap.info, dict):
            key = str(snap.info.get('serial') or '').strip()
        return _clip(f'控制器 {key[-4:]} · 原始记录与历史')
    return state.get('history_note', '尚无记录')


def render_state(state):
    """Return the complete render view for the window widgets."""
    snap = state.get('snapshot')
    note = _history_note(state, snap)
    hs = (snap.history_state if snap is not None
          else state.get('history_state', 'uninitialized'))
    if hs in ('unavailable', 'no_serial', 'empty', 'ready'):
        state['history_note'] = note
    rows = _recompute_history_enabled(state, snap)

    buttons = {}
    if snap is not None:
        for name, (rule, retry) in _button_rules(snap).items():
            buttons[name] = _button_allowed(snap, rule, retry=retry)
        restore_allowed = False
        if _history_row_enabled(snap):
            restore_allowed = _button_allowed(snap, lambda: True)
        buttons['btn_history_restore'] = bool(restore_allowed)
    else:
        buttons = {
            name: False for name in (
                'btn_retry', 'btn_record_before', 'btn_record_after',
                'btn_undo_temp', 'btn_undo_temp_ft', 'btn_quick',
                'btn_quick_force', 'btn_four', 'btn_four_sample',
                'btn_four_cancel', 'btn_range_start', 'btn_range_finish',
                'btn_ft_nudge', 'btn_ft_undo', 'btn_ft_redo',
                'btn_ft_start', 'btn_ft_saved', 'btn_ft_save',
                'btn_history_clear', 'btn_history_restore')
        }
    for row in rows:
        if row.get('kind') == 'entry' or row.get('kind') == 'original':
            row['enabled'] = bool(
                _history_row_enabled(snap)
                and _button_allowed(snap, lambda: True)) if snap else False
    history_rows = [copy.deepcopy(row) for row in rows]

    return {
        'status': _clip(state.get('status', '')),
        'checks': dict(state.get('checks') or {}),
        'drift': state.get('drift', '-'),
        'reach': state.get('reach', '-'),
        'ready': state.get('ready', '-'),
        'still': state.get('still', '-'),
        'compare': state.get('compare', '-'),
        'center_result': state.get('center_result', '-'),
        'four_status': state.get('four_status', '未开始'),
        'range_status': state.get('range_status', '未开始'),
        'range_progress': state.get('range_progress', '-'),
        'range_warn': state.get('range_warn', '15 秒后可提前完成。'),
        'range_result': state.get('range_result', '-'),
        'ft_status': state.get('ft_status', '-'),
        'ft_hint': state.get('ft_hint', '-'),
        'ft_active': state.get('ft_active', '-'),
        'ft_rows': list(state.get('ft_rows') or []),
        'ft_battery': state.get('ft_battery', '-'),
        'save_result': state.get('save_result', '-'),
        'history_note': note,
        'history_rows': history_rows,
        'buttons': buttons,
        'goto_finetune': bool(state.get('goto_finetune')),
        'clear_save_entry': bool(state.get('clear_save_entry')),
        'save_confirm_text': state.get('save_confirm_text', ''),
        'history_state': hs,
    }
