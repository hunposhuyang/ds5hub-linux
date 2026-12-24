# ADR-0007: 默认输出所有权收敛与音频路由边界

- 状态：Proposed
- 日期：2026-12-24
- 关联 ADR：ADR-0002 延迟预算与样本时钟契约、ADR-0003 输出调度与来源仲裁、
  ADR-0005 蓝牙音频/触觉流边界与所有权、ADR-0006 运行状态只读投影与观察接口
- 关联路线图：P0-03 低延迟与缓冲工程、P0-04 统一输出调度器、P1-07 低延迟采集与
  接入、P1-08 扬声器 × 触觉同步（仅关联，均未在本决策实现）
- 决策者：待评审

## 背景与问题

系统默认输出（PulseAudio/PipeWire default sink）的发现、恢复、切换与状态发布
此前分散在 `Engine`、`MicBridge` 与 `AudioBackend` 三处，各自维护 baseline、
DualSense 一次性恢复窗口、手动选择记忆、虚拟麦克风占用后的恢复目标与错误文本。
这带来几类问题：

- 同一路由策略存在多份状态与判断（`_prior_default_sink`/`_restore_pending`/
  `_manual_dualsense_default`、`_default_sink_target`/`_default_sink_error`、
  `default_sink_restore_error`），引擎与麦克风各自观察默认输出时可能给出不同结论；
- `AudioBackend.create_virtual_sink()` 在创建虚拟 sink 时隐式尝试恢复默认输出，
  调用方无法区分“创建成功”与“默认输出恢复失败”，失败状态只留在 backend 字段；
- 引擎 tick、麦克风 start/pump/stop 与用户切换可能并发执行 sink 命令，缺少统一的
  串行化、epoch/token 校验与单次提交点；
- 虚拟麦克风恢复在 `observe` 与 `ensure` 两条路径上重复实现，重试节奏与错误文本
  不一致（部分 `set_default_sink` 异常路径缺少目标 sink 名称）；
- 音频子进程环境变量剥离表在 `ds5/audio.py` 与 `ds5/audio_probe.py` 各存一份，
  需要定期手工保持一致。

本决策只收敛**系统默认输出**的所有权与恢复/切换边界，与 ADR-0003 的手柄输出字段
仲裁（触觉/扬声器/灯效/扳机来源优先级）正交；它不实现 ADR-0003，也不是 ADR-0003
的前置条件。

## 现状基线

- `ds5/engine.py`：`_default_sink_is_dualsense`、`_capture_default_sink_baseline`、
  `_pick_switch_default_sink`、`_arm_default_sink_restore`、`_observe_default_sink`、
  `_handle_virtual_mic_default`、`switch_default_sink` 与 `_reset_default_sink_state`
  直接读写 `status` 五键并各自调用 backend 的 sink 方法；
  `DEFAULT_SINK_RESTORE_WINDOW = 3.0` 定义在引擎模块。
- `ds5/mic.py`：`MicBridge` 维护 `_default_sink_target`/`_default_sink_error`/
  `_default_sink_retry_at`，在 `ensure_default_sink()` 内以 1 s 节流恢复，并在
  `_restore_default_sink()` 中优先调用 backend 的恢复方法。
- `ds5/audio_backend.py`：`AudioBackend.restore_default_sink_after_virtual()` 与
  `default_sink_restore_error` 承载恢复逻辑；`PulseBackend`/`PipeWireBackend` 的
  `create_virtual_sink()` 隐式触发恢复，`set_sink_volume()` 直接调用私有
  `audio._run_cmd`，虚拟 sink 校验调用私有 `audio._pw_node_is_managed_null_sink`。
- `ds5/audio.py` 与 `ds5/audio_probe.py`：各自定义 `STRIPPED_ENV_KEYS` 与
  `host_env()`。

## 决策

将默认输出路由收敛为单一所有权模块 `ds5/audio_routing.py`（仅标准库），Engine、
MicBridge 与 Backend 通过显式命令 adapter 与之协作；命令/IO 由调用方在短状态锁
外执行，路由层只做状态决策与单次提交。

### 所有权与路由边界

- `AudioRouting` 是默认输出仲裁状态的唯一所有者：负责默认 sink 发现与分类
  （DualSense/虚拟麦克风/普通输出）、baseline 记忆、DualSense 3 s 一次性恢复与
  guard/manual 记忆、活动虚拟麦克风 claim 的目标/1 s 重试/错误文本、用户切换，
  以及 monitor 目标的纯决策（`resolve_monitor_plan`）。
- 模块本身不执行子进程或 IO；所有 sink 查询与设置通过显式 `SinkCommands` 形状的
  adapter 传入：`BackendSinkCommands`（backend 对象）、`AudioModuleSinkCommands`
  （`ds5.audio` 函数）、`MicModuleSinkCommands`（`ds5.mic` 动态函数，保留测试 patch
  接缝）。adapter 在对象缺失或方法不可调用时退化为空值/`False`，可调用方法抛出的
  异常原样上抛，由路由策略决定发布与错误文本；不存在隐式 raw 命令或模块回退。
- 公开读接口返回不可变 `RoutingSnapshot`（含五键 `status_fields()`、baseline、
  pending/manual 状态、活动 claim、虚拟错误与目标）与 `SwitchOutcome`
  （`target`/`snapshot`/`committed`）。`observe`/`capture_baseline`/
  `ensure_virtual_sink` 支持 `output_sink` sentinel：省略时复用已保存控制器输出
  sink，显式传入（含 `None`/`''`）则替换。

### 锁、epoch/token 与单次提交

- 两把锁分层：`_op_lock` 串行化会访问 sink 命令的操作（observe/capture/ensure/
  switch），`_state_lock` 只保护内存状态与快照，不跨越任何 sink 命令或 IO。
  `wait=False` 的操作在 `_op_lock` 被占用时立即跳过（`observe` 返回当前快照，
  `ensure` 返回 `False`），不阻塞引擎 tick。
- 每次 IO 前在 `_state_lock` 内取得 `_state_epoch` 与相关 claim 的 token；IO 返回
  后重新加锁校验 epoch/token，若期间发生 teardown/reset/release 或 claim 被替换，
  则放弃提交并返回当前快照/`False`，避免迟到的观察覆盖已清理的状态。
- 所有策略结果先在锁外算成单一 outcome，再在 `_state_lock` 内一次性提交五键状态、
  baseline、manual 记忆、claim 目标/错误与 `retry_at`；`switch_default()` 仅在
  设置成功且 epoch 未变时返回 `committed=True`。

### 活动虚拟麦克风 claim 与 DualSense 规则

- 虚拟麦克风启动时登记 claim（返回 token），以 `(name, previous)` 记录占用前的
  默认输出；支持多个并发 claim 与自定义虚拟 sink 名称，虚拟名称集合由活动 claim
  与调用方提供的 `virtual_names` 共同判定。释放按名称与 token 校验，旧 token 不会
  释放新 claim。
- `ensure_virtual_sink()` 在 claim 活跃且默认输出正是该虚拟 sink 时恢复目标：优先
  `sticky`/`previous`，跳过任意活动或已知虚拟麦克风；找不到候选时发布
  `无法恢复默认输出：没有可用的输出设备` 并保留可供用户切换的目标。恢复成功到
  普通 sink 时更新 baseline、清除手动记忆并标记 `restored`；成功到 DualSense 时
  不覆盖 baseline，转为手动 DualSense 记忆、给出后声道上混警告并保留切换目标。
- `ensure_virtual_sink()` 成功/尝试后按 `VIRTUAL_RETRY_INTERVAL = 1.0` 设置
  claim 的 `retry_at`；`force=True` 忽略节流。`observe()` 的 claim 分支不走 1 s
  节流，用于状态观察与即时收敛。非虚拟默认输出被观察或 ensure 时，baseline 与
  活动 claim 的 `previous`/`target` 跟随用户选择更新。
- DualSense 输出受 3 s 一次性恢复窗口保护：设备接入后若有可用非 DualSense
  baseline 则尝试恢复一次，窗口过期或失败后清除 pending 并记住手动选择；用户
  切换目标为 DualSense 时清空 baseline 并进入手动 DualSense 记忆，设备重连不再
  用旧 baseline 覆盖。
- monitor 目标解析（非 DualSense 固定 2 声道；DualSense 要求 4 声道与显式声道
  映射，否则拒绝下混）保留原语义，作为纯决策移入路由模块；`ds5/audio.py`
  继续将 `MonitorPlanError` 包装为 `AudioError`。

### Engine/Mic/Backend 迁移

- `Engine` 新增可选 `clock=None`，内部持有共享 `AudioRouting`；baseline 捕获、
  设备接入激活、状态观察（内部快照 helper，legacy 字符串/五键 `status` 行为
  保持）、`_open_audio`/`_refresh_monitor`/tap/`current_default`/`switch_default_sink`
  全部委托路由层。保留五个状态键与 `RuntimeStatus`/UI 读取形状；`_sync_mic()` 以
  2 s 节奏调用麦克风 `ensure_default_sink(force=True)`；teardown 调用
  `deactivate_output()`，音频 drop 路径在 `_audio_io_lock` 外通过 epoch 重置状态
  （best-effort 发布注释说明并发 drop/teardown 的状态矩阵）。
- `MicBridge` 新增可选 `sink_commands`/`routing`（默认按 backend 选择
  `BackendSinkCommands`，否则 `MicModuleSinkCommands`；默认持有私有
  `AudioRouting`，Engine 注入共享实例）；启动顺序为读取 previous → 登记
  claim → 创建虚拟 sink → `ensure(force=True, wait=True)`。`ensure_default_sink()`
  签名保持 `(force=False)`，内部改走 `wait=False` 的非阻塞跳过；成功路径、异常
  `finally`、pump 退出与 stop 均按 token 释放 claim。`status()` 在自锁外读取路由
  错误并继续填入 `error`/`default_sink_error`；旧的私有委托方法保留，`MicModule`
  动态 patch 接缝保留。
- `AudioBackend` 移除 `restore_default_sink_after_virtual()`、
  `default_sink_restore_error` 与 `create_virtual_sink()` 的隐式恢复，保留传输、
  虚拟 sink 创建回退与 monitor 应用；命令调用改经公开 seam
  `audio.run_command()`/`audio.set_pulse_sink_volume()`/
  `audio.pw_node_is_managed_null_sink()`，已删除的恢复 API 不保留 wrapper。
- 环境剥离表去重为 `ds5/audio_env.py`（仅标准库，`STRIPPED_ENV_KEYS` 与
  `host_env(env=None)`）；`ds5/audio.py` 与 `ds5/audio_probe.py` 保留兼容别名/
  wrapper；`sanitize_audio_env` 与 `ds5/appimage.py` 未改动。

### 行为保持与已知收敛

- 默认路由结果、五键 `status` 语义、用户切换与虚拟麦克风恢复的既有行为保持；
  UI/CLI 文案、配置与 RuntimeStatus schema 不变。
- 已知文本/语义收敛：
  - `set_default_sink` 抛异常时错误文本统一为
    `恢复默认输出失败: {target}: {exc}`（旧部分路径缺少 `{target}`）；设置返回
    失败为 `恢复默认输出失败: {target}`，外层意外异常为 `恢复默认输出失败: {exc}`。
  - 用户切换目标为 DualSense 时清空 baseline 并记入手动 DualSense 记忆，避免后续
    设备接入/重连用旧 baseline 覆盖用户选择。
  - 非虚拟 `observe`/`ensure` 会把活动 claim 的目标更新为当前用户选择。
  - `observe` 不走 claim 的 1 s 重试节流，只有 `ensure` 受节流约束。
  - `DEFAULT_SINK_RESTORE_WINDOW` 的唯一来源改为 `ds5/audio_routing.py`，
    `Engine` 不再本地定义常量。

## 实现状态与迁移结果（0.3.4）

- 已按本决策落地（`a4cb186`）：新增 `ds5/audio_routing.py` 与
  `ds5/audio_env.py`，完成 `Engine`/`MicBridge`/`AudioBackend` 迁移与旧恢复 API
  删除。
- 验证：新增 `tests/test_audio_routing.py`、`tests/test_audio_env.py` 并迁移
  `tests/test_audio_backend.py`、`tests/test_mic_bridge.py`、`tests/test_engine.py`、
  `tests/test_behavior_boundaries.py`；完整测试 1329 项通过（硬件/环境相关用例
  跳过）；baseline 确定性字段一致，`tools/ds5_benchmark.py --mode boundary
  --strict` 通过。
- 未做项：P0-03/P0-04/P1-07/P1-08、RuntimeStatus schema、`Engine.status` 126 处
  写入收敛、UI/CLI 文案、appimage profile 与配置项；已知问题 #11/#12/#13 未在
  本版修复。

## 候选方案（未采用）

- 继续在 `Engine`/`MicBridge` 中各自维护默认输出状态、只共享 helper 函数：
  两处 baseline/恢复窗口/手动记忆仍可能分叉，且虚拟麦克风与引擎观察仍会重复
  写五键状态。
- 让路由层直接调用 `ds5.audio` 模块函数：会重新引入对测试 patch 全局函数的隐式
  依赖，且无法注入 backend/麦克风自有命令；显式 adapter 才能保留接缝且无 raw
  回退。
- 把所有 sink IO 放进 `_state_lock`：持锁执行子进程会阻塞快照读取与其余状态访问，
  也容易与引擎/麦克风锁形成长临界区；本决策坚持短状态锁 + IO 在锁外 + epoch/
  token 复核。
- 保留 `AudioBackend.restore_default_sink_after_virtual()` 作为兼容 wrapper：
  会让恢复策略继续留在 backend 且与路由层双写错误状态，故删除且不保留 wrapper。

## 验收标准（可测量）

- [ ] 默认输出发现、分类、baseline、3 s 一次性恢复/guard/manual 记忆、用户切换
  与 monitor 纯决策均由 `AudioRouting` 单点实现，Engine/Mic 不保留重复状态。
- [ ] sink 命令只通过显式 adapter 传入，无隐式 raw/模块回退；adapter 缺失方法
  安全退化，异常按统一错误文本发布。
- [ ] `_op_lock`/`_state_lock` 不跨越 sink IO；epoch/token 校验阻止迟到观察覆盖
  teardown/reset/release 后的状态；`wait=False` 在锁被占用时立即返回。
- [ ] 虚拟麦克风 claim 的多 claim、自定义名称、token 释放、1 s 重试、`force` 与
  DualSense 目标规则有离线测试覆盖。
- [ ] 五键 `status` 键/类型/默认值、legacy `observe` 字符串返回、monitor
  `AudioError` 包装与 UI/RuntimeStatus 读取保持兼容。
- [ ] `host_env`/`STRIPPED_ENV_KEYS` 仅在 `ds5/audio_env.py` 定义，audio/audio_probe
  兼容 wrapper 通过测试；`sanitize_audio_env` 与 appimage 行为不变。
- [ ] 完整测试、baseline 确定性字段与 `tools/ds5_benchmark.py --mode boundary
  --strict` 通过。

## 不做范围

- P0-03 低延迟与缓冲工程、P0-04 统一输出调度器、P1-07 低延迟采集与接入、
  P1-08 扬声器 × 触觉同步；与 ADR-0003 的输出字段仲裁正交，不改变其状态或前置
  关系。
- 修改 RuntimeStatus schema、`Engine.status` 的 126 处写入、UI/CLI 文案、托盘、
  诊断包格式或配置项。
- 修改 appimage profile 与环境清理逻辑、`sanitize_audio_env` 校验规则，或改变
  实际 Pulse/PipeWire 命令语义。
- 修复已知问题 #11/#12/#13。

## 迁移与回退

- 迁移按“新增路由模块与 adapter → 引擎委托 → 麦克风 claim/委托 → backend 删除
  隐式恢复与旧 API → env 去重 → 测试与文档同步”完成；Engine/Mic 保留私有兼容
  委托方法与 `status` 五键，外部调用方无需改动。
- 如需回退，可让 Engine/Mic 恢复各自状态实现并还原 backend 恢复方法；路由模块
  为纯标准库、无持久化状态，删除或旁路不涉及数据迁移。

## 风险与未验证项

- 锁顺序固定为 `_op_lock -> _state_lock`，且 sink IO 在 `_state_lock` 外执行；
  后续若在回调或 adapter 中反向获取 `_op_lock`/`_state_lock` 会引入死锁风险，需
  由并发测试约束。
- `observe`/`ensure` 的 IO 与提交之间状态可能变化，依赖 epoch/token 放弃陈旧
  提交；放弃时返回的快照可能略旧，调用方不应把非 `fresh` 快照当作强一致控制
  依据。
- Engine 对五键 `status` 的发布是 best-effort；并发 drop/teardown 与迟到观察
  的最终一致依赖下一次 observe 收敛，已用注释与测试标注但未做写侧事件化。
- 错误文本收敛（补充 `{target}`）与 DualSense 切换清空 baseline 可能影响依赖
  旧字符串或旧 baseline 记忆的调用方/测试，已在测试中同步；真实 PulseAudio/
  PipeWire 会话与长时间设备插拔未单独实测，由离线 fake 命令测试与既有边界基准
  代表。

## 参考

- `ds5/audio_routing.py`、`ds5/audio_env.py`、`ds5/audio.py`、
  `ds5/audio_probe.py`、`ds5/audio_backend.py`、`ds5/mic.py`、`ds5/engine.py`
- `tests/test_audio_routing.py`、`tests/test_audio_env.py`、
  `tests/test_audio_backend.py`、`tests/test_mic_bridge.py`、
  `tests/test_engine.py`、`tests/test_behavior_boundaries.py`
- `docs/adr/0002-latency-and-clock-contract.md`、
  `docs/adr/0003-output-arbitration.md`、
  `docs/adr/0005-bt-stream-pipeline-boundary.md`、
  `docs/adr/0006-runtime-status-projection.md`
- `docs/roadmap-issues.md`、提交 `a4cb186`
