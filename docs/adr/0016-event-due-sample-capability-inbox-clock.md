# ADR-0016: 事件时间戳、能力协商、inbox 顺序与时钟原点

- 状态：Proposed
- 日期：2026-12-24
- 关联 ADR：ADR-0002 延迟预算与样本时钟契约、ADR-0003 输出调度与来源仲裁、
  ADR-0010 触觉事件目录单源化与命令构建边界、
  ADR-0013 输出字段所有权/ControlSink/P2-09 规范门禁、
  ADR-0015 蓝牙高质量降采样器/延迟遥测/配置边界
- 关联路线图：P0-04 统一输出调度器（协议/时间线/inbox 部分）、
  P0-03 低延迟与缓冲工程（时钟原点/漂移契约）
- 决策者：评审通过（critic APPROVE，v10）

## 背景与问题

- ADR-0002 已在 0.3.2 落地内部 `SampleClock`/`Timeline` 与 `HapticMixer.schedule`
  的 `due_sample`，但 wire 协议没有时间戳字段，`Event` 也没有 `due_sample`；
  同时事件协议 hello/welcome 没有能力协商，旧服务端/新客户端无法安全判断是否
  支持 due_sample。
- `HapticMixer.process` 当前顺序为：先 `take_due` 得到 at_start/later，再 drain
  inbox batch（全部按 ASAP 块首应用），最后应用 later；这导致同批带 `due_sample`
  的事件要么被忽略字段，要么被延后/丢失，且 later 与新提交的排序、共享 2 event
  cap、clear cutoff 与容量拒绝语义需要精确冻结。
- 新客户端若对旧服务端发送 `due_sample` 会收到未知字段忽略或错误；旧客户端
  连接新服务端时 hello/welcome 形状必须逐字保持；`event_scheduler_enabled`
  关闭时收到 due 事件必须被拒绝且不消耗限流 token。
- 时钟原点在 Engine 启动、音频重开、设备重连、停止/重启四条路径上没有统一
  文档契约，旧 due 值可能跨重开意外生效；需要冻结原点与 pending 处理规则。

本 ADR 冻结 `Event`/wire `due_sample`、hello/welcome capability 协商、
`schedule()` 冲突规则、`HapticMixer` 四阶段块顺序、状态条件键与时钟原点四路径；
不声称代码已实现。

## 现状基线

- `ds5/haptic_catalog.py`：`Event` 冻结 dataclass（字段 `event/variant/intensity/
  pan/seq`，`seq: int|None=None`），`build_wire_event` 校验顺序固定为
  `event → variant → intensity → pan → seq`，未知额外键忽略，
  `MAX_SEQ=2**53-1`。
- `ds5/event_proto.py`：`parse_command` 委托 wire builder 并映射
  `CatalogError → ProtocolError(code, msg, fatal=False)`；hello/welcome 解析/
  构建不接受 capabilities；`PROTOCOL_VERSION=1`、限流/会话/超时常量固定。
- `ds5/event_server.py`：客户端 hello/welcome 握手；每 Event token/限流计数；
  `event_scheduler_enabled` 配置/参数当前不存在。
- `ds5/timeline.py`：`Timeline.submit(session_id, command, due_sample=None)` 返回
  bool，容量满拒绝并计 `_rejected_capacity`；`take_due(start, end)` 返回
  `DueOp(offset, session_id, command, effective_due, late_samples,
  admission_seq)`，迟到钳制到块首、空块也可解析 `due == start`；`clear_session`
  按 `admission_seq` cutoff 截断 pending。
- `ds5/haptic_mixer.py`：`process` 顺序为 `take_due` → at_start/later 拆分 →
  drain batch → apply at_start → apply batch（`_apply_batch` 全部 at_sample=
  起始）→ apply later；`_EVENTS_PER_BLOCK=2` 共享；`status()` 返回固定键集合
  （inbox 丢弃/时间线计数等）；`schedule()` 当前只允许 Event 带显式
  `due_sample`（Layer/Control 拒绝）。
- `ds5/sample_clock.py`/`ds5/engine.py`：Engine 启动新建 `SampleClock(48000)`；
  音频重开/设备重连/停止的 clock 生命周期当前未作为显式文档契约冻结。
- 现有测试：`test_timeline.py`、`test_timeline_golden.py`、
  `test_haptic_mixer.py`、`test_event_proto.py`、`test_event_server.py`、
  `test_engine_events.py`、`test_sample_clock.py` 等锁定旧行为。

## 决策

### 1. `Event.due_sample` 与 wire 校验

- `Event` 末尾新增 `due_sample: int | None = None`（保持位置参数兼容；冻结/
  哈希/相等性语义不变）；位于 `ds5/haptic_catalog.py`。
- 旧 pickle 兼容：
  - 0.3.8 同模块路径写入的 5 字段 `Event` pickle 缺少 `due_sample` 属性时
    回落类默认 `None`（通过 `__new__` 5 字段构造 pickle 往返测试锁定）；
  - 0.3.6 旧 `ds5.event_proto` 模块路径 pickle 仍不保证（ADR-0010 已记录）；
  - `Event` 字段/哈希/相等测试与 ADR-0010 同步更新。
- wire：
  - `build_wire_event` 增加 `due_sample=MISSING` 参数；缺失 → `None`；
  - 显式 `null` 同样接受为 `None`（缺失或 `None` 均视为无时间戳）；
  - 非 `None` 且非合法整数（`bool`/`float`/`str`/负数/`> 2**53-1`）→
    `ProtocolError('bad_request', 'due_sample must be an integer in
    [0, 2**53-1]', fatal=False)`；
  - 校验顺序固定为 **`event → variant → intensity → pan → seq → due_sample`**；
    即旧字段错误优先级不变；未知额外键忽略语义不变；
  - `build_studio_event`/`Engine.studio_event` 不变（不新增 due 参数，保持本地
    试听语义）。
- `parse_command` 将 `CatalogError`/非法 due 均映射为非致命 `ProtocolError`；
  `due_sample:null` 不报错。

### 2. 能力协商（hello/welcome）

- 新客户端 hello 可选字段 `"capabilities": ["due_sample"]`；`parse_hello`
  忽略未知键并解析字符串列表；格式错误按空列表处理，不破坏旧握手。
- `make_welcome(..., capabilities=None)` 仅在非空时增加 capabilities 字段；
  默认/旧客户端形状与 v0.3.8 **逐字一致**；pong 不变。
- EventServer 广告规则：
  - 仅当 `event_scheduler_enabled=True` **且**客户端请求 `due_sample` 时，
    welcome 才包含 `"due_sample"` capability；
  - 关闭（`event_scheduler_enabled=False`）时收到携带 `due_sample` 的事件：
    返回非致命 `error: bad_request / due_sample is not enabled`，**不入队、
    不消耗 token**；限流/每 Event token 语义不变；
  - 旧服务端忽略 hello 额外键且 welcome 无 capabilities → 新客户端检测 old-server
    回退，不发送 `due_sample`；新服务端/旧客户端保持旧形状与行为。
- 能力协商只覆盖 due_sample；0.4.0 不新增其它 wire 能力/消息。

### 3. `schedule()` 冲突规则

- 非 Event 带 `due_sample` 仍 `ValueError`（Layer/Control 拒绝）。
- Event 的 `Event.due_sample` 与 `schedule(..., due_sample=...)` 参数同时存在
  且不同 → `ValueError`；两者相同接受一次（不产生重复/覆盖）；
- 非法值由 `Timeline.submit` 拒绝（非负整数约束）；`schedule` 返回语义保持。

### 4. `HapticMixer` 四阶段块顺序与容量/clear

每个处理块 `n` 帧、`start=clock.position`、`end=start+n`，顺序固定：

1. **阶段 1：旧 `take_due(start, end)` + `at_start`**
   - 先取既有时间线到期操作，拆分为 `offset==0`（`at_start`，含旧 pending
     迟到/块首到期）与 `offset>0`（`later`）；
   - `at_start` 在 inbox batch 之前按旧顺序应用（旧 pending 的 admission_seq
     先于本块新提交）。
2. **阶段 2：drain inbox batch（drain 顺序）**
   - `clear`/`SessionClosed`：保持旧清除语义，设置会话 cutoff（`admission_seq`）
     截断该会话时间线 pending；clear 跳过的项不计入 event cap/dropped；
   - `Layer`：立即旧语义应用；
   - 无 `due_sample` 的 `Event`：立即旧 ASAP 语义在块首应用；
   - 带 `due_sample` 且 `due_sample <= start` 的 `Event`：**在命令原位置立即
     应用**（保持同批无 due/已到期 due 的 drain 顺序，不晚一块）；`due < start`
     计 late、`due == start` 计 on-time；共享 event cap；
   - 带 `due_sample` 且 `due_sample > start` 的 `Event`：立即提交
     `timeline.submit`（**不立即应用**）；若时间线满载，拒绝并计
     `timeline_rejected_capacity` + `inbox_due_rejected`（不占用 event cap）；
     batch 内 clear cutoff 语义对已提交项仍生效（cutoff 按 admission_seq 在
     解析时取消）；
   - 同一批的命令仍共享 drain 顺序；批内 clear 在命令原位置生效。
3. **阶段 3：再次 `take_due(start, end)`**
   - 捕获阶段 2 新提交且在本块到期的操作（new_due）；
   - late due 本块按 `offset=0` 解析并计 late，不推迟到下一块；
   - 仍按 `Timeline` 的 `(effective_due, admission_seq)` 规则返回。
4. **阶段 4：合并阶段 1 later 与阶段 3 new_due**
   - 按 `(effective_due, admission_seq)` 合并应用：旧 pending admission_seq 先
     于本块新提交；同批按 drain 顺序（submit 顺序即 admission_seq 顺序）；
   - 被同块 clear/SessionClosed cutoff 截断的项跳过并计 `timeline_cancelled`
     （不消耗 event cap、不计 dropped）；事件按 `start + offset` 触发。

- 共享上限与统计：
  - 所有阶段 Event 共享 `_EVENTS_PER_BLOCK = 2`；超过上限计 dropped；
  - `clear` 跳过不计入 dropped/event cap；
  - 无 per-command ack；容量/拒绝计数通过 `mixer.status()`、Timeline 计数与
    `RuntimeStatus.telemetry()` 暴露；inbox 仍保持 drop-oldest。
- 条件状态键（保持旧默认键集合）：
  - `HapticMixer(..., scheduler_enabled=False)` 默认（旧构造/测试）→ `status()`
    键集合完全不变；
  - 仅当 `HapticMixer(..., scheduler_enabled=True)`（Engine 在
    `event_scheduler_enabled=True` 时传入）时添加固定 `'due_scheduler'` 子字典，
    含 `inbox_due_rejected`、`timeline_rejected_capacity`、`late`、
    `late_samples`、`dropped` 等，键集合固定；
  - `RuntimeStatus.telemetry()` 无论 scheduler 开关都提供拒绝/迟到计数（关闭
    时 0）；`inbox_due_rejected` 不进入旧默认 status 键集合；
  - 精确测试断言默认无新键、启用后键集合固定。

### 5. 时钟原点四路径

- **Engine 启动**：新建 `SampleClock(48000)`，原点 0；
- **音频输出重开**：保持同一次 Engine run 的同一 `SampleClock` 与当前位置，
  丢弃 pending 事件/时间线操作；无音频时不推进样本位置；
- **同一次 Engine run 设备重连**：保持时钟原点与当前位置，丢弃 pending；
  stale 块计数行为保持（`stale_blocks`）；
- **Engine stop/start**：新建时钟/新原点；旧 `due_sample` 不跨重启有效
  （文档明确；旧客户端重连需重新握手/重新发送事件）。
- `due_sample` 是 host `SampleClock` 样本域；BT 45k/真机跨时基映射不在本
  ADR 范围（ADR-0002 未做项保持）。

## 验收标准（分层）

### 离线验收（0.4.0 目标）

- [ ] `Event` 字段追加在末尾、位置参数/冻结/哈希/相等兼容；0.3.8 同模块 5 字段
  pickle 往返回落 `due_sample=None`；0.3.6 旧模块路径不保证已注明。
- [ ] wire：缺失/显式 `null` → `None`；bool/float/str/负数/`>2**53-1` 返回精确
  `ProtocolError('bad_request', 'due_sample must be an integer in [0, 2**53-1]',
  fatal=False)`；校验顺序固定 `event→variant→intensity→pan→seq→due_sample`；
  旧字段错误优先级/未知键忽略不变；studio 路径不变。
- [ ] hello/welcome：旧形状逐字一致；capabilities 可选字段、未知键忽略、坏格式
  按空；`make_welcome(capabilities=None)` 不增字段；pong 不变；old-server 检测
  与新客户端不发送 due；`event_scheduler_enabled=False` 收到 due 返回非致命
  `bad_request / due_sample is not enabled`、不入队、不消耗 token；限流/token
  计数不变。
- [ ] `schedule()`：非 Event due `ValueError`；Event.due 与参数冲突 `ValueError`、
  同值接受一次；非法值由 Timeline 拒绝。
- [ ] 四阶段顺序矩阵：同批无 due/已到期（due<start、due==start）按 drain 顺序
  立即应用，不晚一块；未来 due 提交时间线；阶段 3 捕获本块新到期；阶段 4 按
  `(effective_due, admission_seq)` 合并；旧 pending admission_seq 先于新提交；
  同批 submit 顺序保持；clear/SessionClosed cutoff 前后、跨块、clear 跳过不计；
  共享 2 event cap、超限 dropped、容量拒绝计数；late/late_samples 精确；无
  per-command ack；inbox drop-oldest 不变。
- [ ] `scheduler_enabled=False` 默认 `status()` 键集合不变；`True` 时固定
  `due_scheduler` 子字典键；`RuntimeStatus.telemetry()` 关闭/开启都提供拒绝/
  迟到计数（关闭 0）。
- [ ] 时钟原点四路径：启动新建/音频重开保持位置丢 pending/无音频不推进/设备
  重连保持原点丢 pending/stop-start 新原点旧 due 失效；测试覆盖。
- [ ] 旧 timeline/mixer/event/server golden 与默认路径无回归；完整测试与
  baseline 通过。

### 真机验收（hardware pending，0.4.0 不勾选）

- [ ] 并发事件 + 系统音频 + 扬声器 + 内核 FF/灯效同时运行：输出确定、无覆盖/
  越界、无爆音；真实 BT 分块/延迟下 due 调度误差记录（声明粒度为 host
  SampleClock 样本级；BT 物理延迟另测）。
- [ ] 真实设备重连/音频重开/弱链路/空闲恢复下时钟原点与 pending 丢弃行为符合
  预期，无重复触发/丢事件。

## 迁移与回退

- 默认 `event_scheduler_enabled=False`：EventServer 不广告 due_sample；旧
  hello/welcome/事件形状与行为保持不变；`HapticMixer` 默认 `scheduler_enabled=
  False` 不新增 status 键。
- wire 字段为可选新增；旧客户端/旧服务端完全兼容；新客户端检测无 capability
  自动回退不发送 due；`due_sample:null` 与缺失等价。
- 回退：关闭 `event_scheduler_enabled` 即禁用服务端 due 能力；`schedule`/内部
  Timeline 旧路径保留；不改协议版本/旧字段/限流。
- 旧 pickle：同模块 0.3.8 pickle 通过类默认回落；跨版本旧模块路径 pickle
  不作为兼容契约。

## 风险与未验证项

- 四阶段与 clear cutoff/inbox drain/容量交互复杂，需要矩阵测试锁定；任何顺序
  改动都可能改变事件触发时机/统计。
- `due_sample` 仅 host 样本域；BT 45k/物理延迟/跨时基映射与真实并发 FF 行为
  未实测。
- old-server 检测依赖 welcome 无 capabilities；第三方/中间层若伪造该字段需
  按协议文档处理，0.4.0 不扩展协商版本。
- 时钟原点跨重启语义变化（旧 due 不跨重启有效）需要客户端/上层文档同步；
  外部持久化 due 的调用方需自行重基准。

## 参考

- `ds5/haptic_catalog.py`（`Event`、`build_wire_event`、`MAX_SEQ`）、
  `ds5/event_proto.py`（`parse_command`、`parse_hello`、`make_welcome`、
  `ProtocolError`）、`ds5/event_server.py`、`ds5/timeline.py`
  （`Timeline.submit`/`take_due`/`DueOp`）、`ds5/haptic_mixer.py`
  （`schedule`/`process`/`_apply_batch`/`_apply_due`/`status`、
  `_EVENTS_PER_BLOCK`）、`ds5/sample_clock.py`、`ds5/engine.py`
- `docs/adr/0002-latency-and-clock-contract.md`、
  `docs/adr/0003-output-arbitration.md`、
  `docs/adr/0010-haptic-catalog-single-source.md`、
  `docs/adr/0013-output-ownership-control-sink-p2-09.md`、
  `docs/adr/0015-quality-bt-downsampler-latency-telemetry-config.md`
- `docs/roadmap-issues.md`（P0-03、P0-04）
- 现有测试：`tests/test_timeline.py`、`tests/test_timeline_golden.py`、
  `tests/test_haptic_mixer.py`、`tests/test_event_proto.py`、
  `tests/test_event_server.py`、`tests/test_engine_events.py`、
  `tests/test_sample_clock.py`

## 实现状态（0.3.11，P0-04a）

- **协议/值对象（`ds5/haptic_catalog.py`、`ds5/event_proto.py`）**：
  `Event` 末尾追加 `due_sample: int | None = None`，位置参数/冻结/哈希/相等
  语义保持；0.3.8 同模块 5 字段 `Event` pickle 缺少该属性时回落类默认 `None`
  （0.3.6 旧 `ds5.event_proto` 模块路径仍不保证）。`build_wire_event` 新增
  `due_sample=MISSING`：缺失或显式 `null` 接受为 `None`，非 `None` 非法值返回
  精确 `ProtocolError('bad_request', 'due_sample must be an integer in
  [0, 2**53-1]', fatal=False)`；校验顺序固定为
  `event → variant → intensity → pan → seq → due_sample`；未知额外键忽略、
  `build_studio_event`/`Engine.studio_event` 不变。
- **能力协商（`ds5/event_proto.py`）**：hello 可选 `capabilities:
  ["due_sample"]`，`parse_hello` 忽略未知键并仅保留字符串项（坏格式按空）；
  `make_welcome(..., capabilities=None)` 仅非空时添加字段，默认/旧客户端
  welcome 形状逐字保持、pong 不变；欢迎消息无 capabilities 时按 old-server
  回退，新客户端不发送 `due_sample`。
- **EventServer（`ds5/event_server.py`）**：新增 `scheduler_enabled=False/True`
  参数；仅当启用且客户端在 hello 请求 `due_sample` 时，welcome 才广告
  `["due_sample"]`；关闭时收到携带 `due_sample` 的事件返回非致命
  `bad_request / due_sample is not enabled`，不入队、不消耗 token，限流/token
  语义不变。
- **HapticMixer（`ds5/haptic_mixer.py`）**：`schedule()` 实现 Event 自身
  `due_sample` 与显式参数冲突 `ValueError`、同值接受一次、非 Event 仍拒绝；
  `process()` 实现四阶段块顺序：旧 `take_due` + `at_start` → drain inbox
  （同批无 due 与 `due <= start` 在命令原位置立即应用、未来 due 提交 Timeline、
  clear/SessionClosed cutoff 语义保留）→ 第二次 `take_due` → 阶段 1 `later`
  与阶段 3 `new_due` 按 `(effective_due, admission_seq)` 合并；共享
  `_EVENTS_PER_BLOCK=2` event cap、容量拒绝计数、late/late_samples、drop 统计
  与 clear 跳过不计语义。`scheduler_enabled=False` 默认 `status()` 键集合
  不变；仅 `scheduler_enabled=True` 时新增固定键 `due_scheduler` 子字典
  （`inbox_due_rejected`/`timeline_rejected_capacity`/`late`/`late_samples`/
  `dropped`）。
- **Engine 接线与遥测（`ds5/engine.py`、`ds5/latency_telemetry.py`）**：
  `_start_event_server` 按 `event_scheduler_enabled`（默认 False）向
  EventServer/HapticMixer 传入 `scheduler_enabled` 并共享 `SampleClock`；
  `LatencyTelemetry.record_scheduler` 接入 mixer 迟到/容量拒绝/drop 计数，
  `RuntimeStatus.telemetry()` 始终提供字段（关闭时计数为 0）。
- **时钟原点四路径测试**：Engine 启动新建 `SampleClock`；音频输出重开保持
  位置并丢弃 pending；无音频不推进位置；stop/start 新建原点使旧 `due_sample`
  失效。
- **测试**：新增 `tests/test_event_due_protocol.py`、
  `tests/test_haptic_mixer_due.py`、`tests/test_wave2_integration.py`（13 项）；
  追加 `tests/test_haptic_catalog.py`、`tests/test_event_proto.py`、
  `tests/test_event_server.py`、`tests/test_haptic_mixer.py`、
  `tests/test_runtime_status.py`、`tests/test_engine.py` 等；全量 unittest
  **1763 tests OK（skipped=4）**，`git diff --check` 通过，默认行为/旧形状/旧键
  无回归。
- **默认与兼容**：`event_scheduler_enabled=False` 为默认，不广告 due，旧
  hello/welcome/事件形状与默认 status 键保持不变；关闭开关即回退。真机并发
  （事件+系统音频+扬声器+内核 FF/灯效同时运行）、真实 BT 分块/延迟下 due
  误差与真实设备重连/音频重开行为仍为 hardware pending。
- **范围（0.3.11 当时状态，历史）**：本版仅完成 P0-04a（协议/时间线/inbox/
  能力协商/时钟原点）；当时 P0-04b 输出仲裁/`ControlSink`/`observe`/
  `enforce` 尚未实现、归 Wave3，P0-04 仅部分完成；**P0-04b 已在 0.3.12
  实现、P2-09 控制任务已在 0.3.13 实现**（见 ADR-0013），P0-04 离线部分
  0.4.0 完成，真机 pending 保持。本 ADR 状态保持 Proposed，原验收 checkbox
  保持 `[ ]`。

## 实现状态（0.3.12 / 0.3.13 / 0.4.0）

- **P0-04b 输出所有权（0.3.12）**：按 ADR-0013 落地 `ControlSink`/
  `ControlCoordinator`/`off|observe|enforce`、BT `common47` base/overlay 全
  路径、USB advisory 与默认 off 行为；**P0-04 离线部分（P0-04a + P0-04b）
  至此完成**，默认 `event_scheduler_enabled=False`、`control_arbiter_mode=
  'off'`，旧形状/旧键/默认路径无回归。
- **P2-09 控制任务调度（0.3.13）**：按 ADR-0013 落地
  `ControlTaskScheduler` 与 Engine 控制任务 API（仅 enforce 惰性创建、
  约 20 ms host tick、只释放自有 claim、stale 检测），不新增控制任务外部
  wire；详见 ADR-0013。
- **0.4.0 最终状态（Wave5）**：0.4.0 范围唯一可选协议字段是本 ADR 的
  0.3.11 向后兼容 `due_sample`/`capabilities`——默认
  `event_scheduler_enabled=False` 不广告、旧 hello/welcome/事件形状逐字
  兼容；Wave4/Wave5 无新增 wire/外部协议，Wave5 只读审计确认无默认路径/
  旧配置/旧 RuntimeStatus/Bridge schema 回归。
- **真机 pending（0.4.0 不勾选）**：并发事件+系统音频+扬声器+内核 FF/灯效
  同时运行、真实 BT 分块/延迟下 due 调度误差、真实设备重连/音频重开/弱链路/
  空闲恢复下的时钟原点与 pending 丢弃行为；原验收 checkbox 保持 `[ ]`。
- **状态**：本 ADR 保持 Proposed；0.4.0 = offline foundation + opt-in，
  不是 issue-complete。
