# ADR-0008: 校准工作流所有权与基线边界

- 状态：Removed（v0.5.0 移除摇杆校准功能后失效）
- 日期：2026-12-24
- 关联 ADR：ADR-0005 蓝牙音频/触觉流边界与所有权、ADR-0006 运行状态只读投影与观察
  接口、ADR-0007 默认输出所有权收敛与音频路由边界
- 关联路线图：无（与 P1-06 执行器响应校准无关；不修改 `docs/roadmap-issues.md`）
- 决策者：待评审

## 背景与问题

USB 有线 DualSense / DualSense Edge 的摇杆校准与微调窗口此前把交互状态、协议
会话调用、后台线程、防抖定时器、50 ms 输入跟踪与全部中文文案/按钮使能规则都放在
`ui/calibration_window.py` 中，带来几类问题：

- 业务状态与 GTK 控件耦合，流程、协议调用顺序与并发完成顺序只能在 fake GTK 下做
  白盒测试；
- preflight 读到的“上次保存基线”由窗口、会话与校准历史分别维护，保存/撤销/重开
  窗口后基线可能分叉；
- `save_permanent()` 只写设备，不提交已保存基线或历史条目，窗口在保存成功后自行
  补写，失败/待重启路径容易不一致；
- 50 ms tick 与自动外圈直接读取引擎输入与历史，且旧路径优先走 legacy
  `debug_input()`，没有强制只走只读投影的轻量输入；
- 后台线程回调与关闭/重入缺少统一 generation/token 约束，迟到结果、取消防抖与
  失败回退难以枚举。

本决策只收敛校准**交互工作流**的所有权、宿主/调度接缝与基线提交边界。它与路线图
P1-06「执行器响应校准」（手柄音圈频响/灵敏度/相位测量与补偿）无关，不修改
`docs/roadmap-issues.md`，也不实现或改变任何校准协议命令。它延续 ADR-0005 的深
模块/所有权收敛方式与 ADR-0006 的只读投影/轻量输入边界；ADR-0007 虽同属所有权
收敛系列，但针对默认输出路由，与校准无关。

## 现状基线

- `ui/calibration_window.py`（1669 行）同时持有 `_session`/`_info`/`_model`/
  `_sent`/`_ft_timer`/`_busy`/`_four`/`_range_tracker` 等状态，通过 `_run()` 起
  后台线程并在完成回调里直接更新 GTK 控件；中文提示、按钮规则与历史行使能散布在
  `_refresh_buttons()` 等渲染方法中。
- 窗口 50 ms 定时器通过 `_read_input_snapshot()` 优先 legacy `debug_input()`，
  再回退 `runtime_status().input()`，自动外圈也复用该读取；历史记录直接通过
  `session.history` 读写。
- `CalibrationSession.load_finetune()` 在 `_info is None` 时隐式执行 `preflight()`，
  且只在 `_ft_model is None` 时创建模型；`preflight(save_baseline=True)` 从历史
  `saved_values` 或当前设备微调值确定 `_saved_ft_baseline`；`undo_temporary()` 用
  该基线校验复位结果。
- `save_permanent()` 只负责设备写入/回读/写入保护，成功后不更新
  `_saved_ft_baseline`、`_ft_model.saved` 或校准历史；窗口在保存成功后自行写
  `session._saved_ft_baseline` 与历史条目。
- ADR-0006 的只读投影已提供 `input()` 轻量快照与 `calibration()` 可用性视图，但
  校准窗口仍混用 legacy 输入/可用性读取。

## 决策

将校准交互收敛为 GTK-free 深模块 `CalibrationWorkflow`
（`ds5/calibration_workflow.py`，仅标准库与 `ds5.calibrate`），GTK 窗口只做控件
渲染/按钮转发/50 ms tick；宿主访问与后台调度通过显式接缝注入，状态以不可变快照
交给纯函数 presenter 渲染。

### GTK-free CalibrationWorkflow 深模块

- `CalibrationWorkflow` 是校准交互状态与命令的唯一所有者：preflight 与会话生命
  周期、中心/四步/外圈引导、12 项微调解算与手柄/键盘联动、90 ms 防抖写入、自动
  找外圈、撤销/保存/恢复历史/清空历史、50 ms 输入跟踪 tick 与关闭/重入。状态由
  所有者线程修改，后台 worker 只调用会话协议、公开睡眠接缝与宿主输入读取。
- 常量与提示码集中：`TICK_SECONDS=0.05`、`DEBOUNCE_SECONDS=0.09`、
  `AUTO_SLEEP_SECONDS=0.06`、`AUTO_MAX_ITERATIONS=21`、`LATCH_DURATION`/
  `LATCH_REPEAT`、`FRESHNESS_SECONDS`、`SAVE_CONFIRM_TOKEN='SAVE'` 与统一
  notice codes（`center_not_still`/`four_not_still`/`four_cancel_pending`/
  `invalid_record`/`disconnected`）。
- 只读输出：`WorkflowSnapshot` 为冻结 dataclass，包含 phase/closed/availability/
  info/model/sent/temp_active/ft_* 写入状态/busy/连接与输入就绪/trackers 汇总/
  battery/auto/four/range/before/after/编辑上下文/history_state/
  save_confirm_text/has_unsaved 等字段；`WorkflowEvent` 为冻结事件
  （`type`/`payload` 及只读别名），`drain_events()` 批量取出。快照与历史视图
  返回副本，不持锁、不做 IO。
- 可用性与历史投影仅通过显式 `refresh_availability()`/`refresh_history()` 读取
  （历史视图缓存也返回深拷贝）；`snapshot()` 与 `history_view()` 不访问 host 或
  历史存储；`tick(input_snapshot)` 注入输入时不访问 host/历史，省略输入时只从
  host 读取一次输入，从不查询可用性或历史。事件对应的刷新标记由
  `AVAILABILITY_REFRESH_EVENTS`/`HISTORY_REFRESH_EVENTS` 声明，UI 在排空事件后
  按需刷新。
- 命令结果通过事件队列统一提示：流程不拼中文文案，只发 `preflight_ok/failed`、
  `calibrated`、`undone`、`saved`、`operation_failed`、`ft_write_failed`、
  `four_cancelled`、`history_restored/cleared/failed`、`save_rejected`、`notice`、
  `closed` 等事件。

### Host / Scheduler 接缝与完成邮箱

- `CalibrationHost` 接缝：`open_session()`/`release_session(session)`/
  `read_input()`/`availability()`；`EngineCalibrationHost` 适配真实引擎：会话走
  `create_calibration_session()`/`release_calibration_session()`（缺失 release
  安全退化），`availability()` 优先 `calibration_availability()` 再
  `runtime_status().calibration()` 再 `RuntimeStatus.from_engine_like()`，
  `read_input()` 优先 `runtime_status().input()`，再 `debug_input()`，最后
  `from_engine_like(...).input()`，不调用 `debug_snapshot()`。
- `CalibrationScheduler` 接缝：`spawn(task, on_complete)`、`wake()`、
  `schedule(delay_seconds, callback)`、`cancel(handle)`。`GtkCalibrationScheduler`
  使用 daemon 线程启动 worker、`GLib.idle_add` 唤醒所有者循环、
  `GLib.timeout_add` 单次防抖定时器与 `GLib.source_remove` 取消；启动失败返回
  `False`，所有 GLib 调用异常安全退化。
- 完成邮箱：worker 结束时把 `(kind, ctx, ok, payload)` 放入 `queue.Queue` 再调用
  `scheduler.wake()`；所有者线程在 `tick()` 与 `drain_completions()` 中排空并
  提交。`wake()` 失败不影响正确性（下一次 tick 仍会 drain，不会卡住 busy）；
  调度器缺失或定时器创建失败时防抖回调同步执行。
- 每个异步上下文携带 `generation`、`session`、可选 `auto_token`/`four_op`/
  `range_op`；`close()` 与 preflight 重入递增 generation 并取消自动外圈 token、
  防抖定时器与 pending 标记，owner 提交前校验 generation/session/token，迟到或
  已取消结果只释放资源/清理标志而不改状态。

### 快照、presenter reducer 与薄窗口

- `ui/calibration_presenter.py` 为纯函数层（无 GTK/gi）：`initial_state()`、
  `apply_event(state, event)`、`apply_snapshot(state, snap)`、
  `apply_history_view(state, view, snap=None)` 与 `render_state(state)`。负责全部
  中文文案、检查行/比较文本、微调行与状态、四步/外圈/粘滞结果、按钮使能规则、
  历史行过滤与动态使能、保存确认与提示刷新标记。
- 窗口 `ui/calibration_window.py` 变薄为 GTK adapter：构建控件、把按钮/输入转发
  到 workflow 命令、执行 50 ms tick，并按固定顺序 `_pump_workflow()` 渲染：
  `drain_events` → `apply_event` → `refresh_availability` → `refresh_history` →
  `snapshot` → `apply_snapshot` → `apply_history_view` → `render_state`。保留
  `_closed`、`_cleanup()` 与 `open_calibration_window()` 兼容行为（关闭清理定时
  器、关闭 workflow、清主窗口引用、复用未关闭窗口）。
- 窗口仍负责编辑上下文同步、保存确认输入框、关闭前未保存确认对话框与 GTK 生命
  周期；不再持有协议状态、历史缓存或业务线程。

### 基线所有权与原子保存提交

- 基线归属分层：`CalibrationSession` 是当前会话的权威，`_saved_ft_baseline` 通过
  公开 `saved_baseline` 返回副本；`preflight(save_baseline=True)` 优先采用历史中
  合法 `saved_values`，否则用当前设备微调值。`CalibrationHistory` 按控制器
  `history_key(serial)` 持久化 `saved_values` 与保存/微调条目。
- 会话接口补齐：`sleep(seconds)` 公开为 worker 睡眠接缝；`reload_finetune()` 在
  会话锁内按旧协议序列重读微调值并更新 `_finetune`，不触发隐式 preflight、不
  创建/修改 `_ft_model`；`load_finetune()` 保留旧 wrapper 语义（`_info is None`
  隐式 preflight、仅 `_ft_model is None` 创建模型、有效基线条件复制）；
  `FinetuneModel.set_saved(values)` 只替换 `saved`，不改 `values`/undo/redo。
- `save_permanent(expected_values=None, *, history_entry=None)` 保留设备保存/回读/
  写入保护与错误码，成功（含 `pending_reboot`）后在同一会话事务内更新
  `_saved_ft_baseline` 与 `_ft_model.saved`，再按 `saved_values` → `add_entry`
  顺序写历史。历史层内存先更新（`set_saved_values`/`add_entry` 在写盘前提交内存，
  失败可能使内存领先磁盘），历史写盘异常被捕获为 `history_error` 返回，不影响
  设备保存成功；任何设备保存失败（含校验失败、无法锁回、低电量）不修改基线、
  模型已保存值或历史。无序列号时跳过历史写入。
- 保存成功后 workflow 将 `model.saved`/`_sent`/`model.values` 对齐保存值，清
  `temp_active`、`ft_error`、确认文本、防抖 timer 与 pending，并用 `nvs` 更新
  info；`history_error` 只附加到已保存文案。重新 preflight/新会话通过
  `saved_baseline` 读取到新基线。
- 撤销以会话基线为准：`undo_temporary(expect_values=baseline)` 复用既有复位/校验
  序列（协议 trace 不变），`reload_finetune()` 回读后由 workflow 重建模型并
  `set_saved` 基线；撤销成功清 four/range/temp/after。

### 协议兼容与行为收敛

- 不修改任何手柄协议命令、报文、延时、写入保护、电量阈值或确认口令；
  `reload_finetune()`/`load_finetune()`/`undo_temporary()`/`save_permanent()` 的
  既有通信序列与 `undo_temporary` 单次 `range_end` 由 trace 测试冻结。
- 不新增 `tools/baseline_measure.py` 的 calibration 段，既有 baseline 确定性输出
  不变；协议与工作流 trace 以确定性 fake 设备/调度器测试冻结。
- 行为收敛（相对旧窗口记录差异）如下：
  - 微调写入失败：清 `ft_pending`、不自动重试；仅当当前值仍等于失败值才回滚到
    `_sent` 且不记录历史，保留 undo/redo 与更新的编辑。
  - 保存成功：清 `ft_error` 并把 `sent`/模型值对齐保存值；`history_error` 不改变
    设备保存成功结果。
  - 撤销失败：保持 four/range/temp/after 与模型状态，并在操作完成后重新安排
    pending 写入；撤销成功才清 four/range/temp/after 并取消 timer/pending。
  - preflight 重入：仅在非 closed/busy/auto_running/ft_writing 时允许；清空
    info/model/sent/temp/ft_error/引导/前后记录/history_state 等会话 UI 状态、取消
    timer 并释放旧会话，但不主动撤销设备侧已完成中心/外圈临时校准（保持旧可见
    行为）。
  - 保存前置拒绝：会话/模型可用时 battery/confirm 先于 busy/closed/auto/writing
    返回并按 reason 发 `save_rejected`（仅更新 `save_result` 文案），其余拒绝码
    静默返回；所有前置拒绝都不取消 timer/pending、不改模型与会话。设备保存失败
    或 worker 启动失败发 `operation_failed`，保存失败不改基线/历史。
  - 历史清空失败：发 `history_clear_failed`、返回 `False`，保留旧历史行不刷新。
  - 自动外圈：worker 顺序为 write → sleep → read_input → observe（最多 21 轮），
    异常时保留最后一次成功写入为部分成功并上报失败；关闭/取消 token 丢弃迟到
    结果；spawn 失败清 running 并上报失败、保留触发 latch。
  - 测试迁移：旧 `tests/test_ui_logic.py` 校准白盒测试替换为
    workflow/presenter/adapter 等价测试，新增不调 `debug_snapshot()`、轻量输入与
    auto 顺序断言。

## 实现状态与迁移结果（0.3.5）

- 已按本决策落地（`3c370bd`）：新增 `ds5/calibration_workflow.py`、
  `ui/calibration_presenter.py`、`ui/calibration_runtime.py`，迁移
  `ds5/calibrate.py` 基线与保存提交，`ui/calibration_window.py` 缩减为薄适配器
  （1669 行 → 770 行）。
- 验证：新增 `tests/test_calibration_workflow.py`、
  `tests/test_calibration_presenter.py`，补充 `tests/test_calibration_protocol.py`、
  `tests/test_calibration_logic.py` 并迁移 `tests/test_ui_logic.py`；完整测试 1409
  项通过、4 项跳过（硬件/环境相关）；baseline 确定性字段一致，
  `tools/ds5_benchmark.py --mode boundary --strict` 通过；无新增
  `baseline_measure` calibration 段。
- 未做项：P1-06 执行器响应校准（与本次无关，`docs/roadmap-issues.md` 未修改）；
  已知问题 #11/#12/#13 未修复；真实 GTK/硬件长时间交互未单独实测。

## 候选方案（未采用）

- 继续在 `CalibrationWindow` 内保留状态、仅抽 helper 函数：协议、定时器、线程与
  拷贝逻辑仍与 GTK 耦合，无法在无 GTK 下确定性地测试完成顺序与失败回退。
- 把交互状态放进 `ds5/calibrate.py` 协议层：协议模块会混入 UI 流程、中文文案、
  防抖与自动搜索策略，依赖方向与职责边界变差；保持 `calibrate` 只做协议/数据
  模型，工作流独立成深模块。
- UI 直接读取 workflow 内部字段、不做 presenter/snapshot：按钮规则与文案仍分散在
  窗口，无法纯函数测试，且跨线程共享可变状态风险高。
- 基线只留在窗口/历史、会话不拥有：preflight/save/undo/新会话之间仍可能分叉，
  无法在保存事务内原子提交；本决策让会话权威持有、历史持久化、保存成功单点提交。

## 验收标准（可测量）

- [ ] `ds5/calibration_workflow.py` 仅导入标准库与 `ds5.calibrate`，不导入
  GTK/numpy/scipy/engine/bridge/audio/mic；测试断言通过。
- [ ] host/scheduler 接缝完全可注入；完成邮箱在 owner tick/drain 提交，wake 失败
  可由 tick 恢复且不残留 busy；generation/session/auto token 阻止迟到完成修改
  状态。
- [ ] 50 ms tick 注入输入时不访问 host，省略输入时只读取一次 host 输入且不调用
  历史；`snapshot()`/`history_view()` 零 host/历史调用；
  `EngineCalibrationHost.read_input()` 优先 `runtime_status().input()` 且不调用
  `debug_snapshot()`。
- [ ] presenter 纯函数覆盖主题文案、检查行、微调/四步/外圈/历史按钮使能、通知与
  刷新标记；窗口保留 `_closed`/`_cleanup`/`open_calibration_window` 行为且
  `_pump_workflow()` 顺序固定。
- [ ] 基线：`saved_baseline` 返回副本；`save_permanent` 成功/待重启在事务内提交
  baseline/model/history，历史写失败返回 `history_error` 且设备仍成功，保存失败
  不改 baseline/历史；重新 preflight 读到新保存值。
- [ ] 协议 trace：`reload_finetune`/`load_finetune`/`save_permanent`/
  `undo_temporary` 通信序列与旧行为一致；未新增 baseline_measure calibration 段；
  现有确定性 baseline 不变。
- [ ] 行为收敛列表逐项有测试覆盖；完整测试、baseline 与
  `tools/ds5_benchmark.py --mode boundary --strict` 通过。

## 不做范围

- 路线图 P1-06 执行器响应校准（扫频/IMU/麦克风测量、频响模型、补偿参数与输出限幅
  协调）；不修改 `docs/roadmap-issues.md`。
- 修改手柄校准协议命令/报文/时序、写入保护、电量门槛或 SAVE 确认口令；不新增
  `tools/baseline_measure.py` 的 calibration 段。
- 修改 Engine/Bridge/RuntimeStatus schema、其他 UI 页面、托盘、诊断包或配置项；
  不重构 `ds5/calibrate.py` 中与本次无关的协议/模型逻辑。
- 修复已知问题 #11/#12/#13；实现 ADR-0002/0003/0005/0006/0007 的其余未做范围，
  或修改 ADR-0005/0006/0007 的结论。

## 迁移与回退

- 迁移按“新增 workflow 深模块与确定性离线测试 → host/scheduler adapter 与基线/
  保存提交 → presenter 与薄窗口 → 替换旧白盒 UI 测试 → 文档同步”完成；协议与
  历史文件格式不变，无数据迁移。
- `load_finetune()` 保留旧 wrapper、`save_permanent()` 新增参数均有默认值
  （`expected_values` 支持位置或关键字传入，旧关键字调用兼容）；`CalibrationWindow`
  保留 `_closed`/`_cleanup()`/`open_calibration_window()` 供外部与测试兼容。
  如需回退，可恢复旧窗口实现并旁路新 adapter；session 的 `saved_baseline`/
  `reload_finetune`/`save_permanent` 提交是向后兼容的增量，可单独保留或随提交
  回退。

## 风险与未验证项

- workflow 状态假定只在所有者线程访问；worker 只调用会话协议、公开 sleep 与
  host 输入读取。若后续在 worker 直接调用命令或跨线程读快照，需要额外锁/队列
  协议，不能复用当前约定。
- 完成邮箱与 wake 依赖 UI 循环定期 tick（50 ms）；窗口关闭或主循环阻塞时 worker
  可能已完成但未提交，重新打开前依赖 `close()` 的 generation/token 丢弃与资源
  释放。GLib `idle_add`/`timeout_add` 的异常路径已做安全退化，但真实 GTK 主循环
  压力未单独实测。
- 历史层“内存先更新”在写盘失败时会留下内存/磁盘暂时不一致，仅通过
  `history_error` 与界面文案提示；后续是否修复历史存储本身不在本决策范围。
- 行为收敛（写失败不自动重试、保存拒绝码静默、preflight 重入不主动 undo 等）
  可能影响依赖旧行为的测试/调用方，已同步测试；真实 DualSense/Edge 硬件与长时
  间交互未单独测量，由 fake 协议设备、确定性 trace 与离线测试代表。
- 协议序列与延时值依赖既有模拟器验证；不同固件版本的时序差异未测量，但本次未
  改变命令与延时。

## 参考

- `ds5/calibration_workflow.py`、`ds5/calibrate.py`
- `ui/calibration_presenter.py`、`ui/calibration_runtime.py`、
  `ui/calibration_window.py`
- `tests/test_calibration_workflow.py`、`tests/test_calibration_presenter.py`、
  `tests/test_calibration_protocol.py`、`tests/test_calibration_logic.py`、
  `tests/test_ui_logic.py`
- `docs/adr/0005-bt-stream-pipeline-boundary.md`、
  `docs/adr/0006-runtime-status-projection.md`、
  `docs/adr/0007-audio-routing-ownership.md`
- `docs/roadmap-issues.md`（仅说明 P1-06 与本决策无关，未修改）、提交 `3c370bd`
