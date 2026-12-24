# ADR-0013: 输出字段所有权、ControlSink 与 P2-09 规范门禁

- 状态：Proposed
- 日期：2026-12-24
- 关联 ADR：ADR-0003 输出调度与来源仲裁、ADR-0005 蓝牙音频/触觉流边界与所有权、
  ADR-0006 运行状态只读投影与观察接口、ADR-0012 v0.4.0 验收契约与设备身份/能力模型
- 关联路线图：P0-04 统一输出调度器（输出所有权/仲裁部分）、P2-09 自适应扳机与灯效引擎
- 决策者：评审通过（critic APPROVE，v10）

## 背景与问题

- 当前控制输出存在多处直接写入：`Engine._apply_triggers_off()`/`_close_link()`
  无条件发送左右扳机关闭，`BridgeBackend.stop_all()` 发送 mic off+左右 trigger
  off，`BridgeBackend.on_hid_out()` 直接更新 `common47` 并发送即时 `0x31`，
  `Engine._apply_speaker()` 经 `link.send_output()` 写扬声器字段；内核
  `hid-playstation`/游戏 FF 与灯效、本应用事件/波形/扬声器之间没有字段级所有权，
  最后写入者获胜。
- ADR-0003 已决定“字段级所有权表 + 旁路观测 → 接管”，但缺少可落地的接口与
  模式定义：如何不改变默认行为、如何给出可验证的冲突观测、如何在停止时只释放
  本应用 claim 的字段、如何处理 BT 桥接与 USB hidraw 的观测能力差异。
- P2-09 的自适应扳机模式（反馈/阻力/武器/弓/振动等）与过渡字节在仓库中没有可
  查证的协议资料；直接实现命名的“常见效果模式”会变成猜测甚至写坏设备。需要
  先冻结规范门禁：只实现仓库能证明的 `effect_off()` 与调用方原始 11 字节负载。

本 ADR 冻结所有权矩阵、`ControlSink` 接口、`off/observe/enforce` 模式、
BT `common47` base/overlay 全路径、USB advisory 边界、灯效/扳机释放规则、
P2-09 规范门禁与释放/快照结构；不声称代码已实现。

## 现状基线

- `ds5/triggers.py` 仅提供 `effect_off()` → `bytes([0x05] + [0] * 10)`，这是仓库
  中唯一可查证的扳机效果字节。
- `ds5/engine.py`：`_apply_triggers_off()`/`_close_link()` 在关闭链路前发送旧
  mic off + 左右 trigger off；`_apply_speaker()` 构造 speaker/headphone volume、
  `audio_control`/`audio_control2` 字段并经 `link.send_output()` 写入。
- `ds5/bridge.py`：`on_hid_out()` 解析 host common → `self.common47[:] = base`
  并立即构造 `0x31` 报告；`stream_step()` 用 `bytes(self.common47)` 传入
  `pipeline.prepare_write`；`stop_all()` 线程 join 后发旧 mic off + 左右 trigger
  off；`control_write` 当前不存在。
- `ds5/hidproto.py` 已定义 `VALID_FLAG0_*`/`VALID_FLAG1_*`/`VALID_FLAG2_*` 常量
  （含 `VALID_FLAG1_LIGHTBAR_CONTROL=0x04`、`VALID_FLAG1_RELEASE_LEDS=0x08`、
  `VALID_FLAG1_PLAYER_LEDS=0x10`、`VALID_FLAG2_LIGHTBAR_SETUP=0x02` 等）与
  `bt_output()`/`usb_output()` builder。
- `ds5/runtime_status.py`：`debug_metrics()` 17 键、`Bridge.observe()` 9 键、
  六视图与 `SCHEMA_VERSION=1` 已冻结；`RuntimeSources` 支持可选 telemetry
  provider（见 ADR-0015）。
- 当前没有 `ControlSink`、`ControlClaim`、`ControlCoordinator`、`LightState`、
  `TriggerPayload`、`control_arbiter_mode` 配置或控制任务调度器。

## 决策

### 1. 逐字段所有权矩阵（默认 owner / claim 规则）

| 字段/资源 | 默认 owner | 本应用写入规则 | claim / 释放规则 |
|---|---|---|---|
| 触觉 ch2/3（USB 4 声道） | 本应用 DSP + 事件帧 | 默认写入；波形总线启用时波形优先 | 无 HID flag，不进入 `ControlSink` |
| motor_left/right（兼容震动） | 内核/游戏 FF | 本应用默认不写；**0.4.0 不允许 claim** | 无 |
| 系统音频 ch0/1 | 系统输出 | 默认系统音频；`speaker_cue_enabled=True` 时本应用 cue 加性混入 | 不替换系统音频 |
| speaker/headphone volume、`audio_control`、`audio_control2` | legacy 本应用 `_speaker_fields` 配置写 | 默认保持旧写入；arbiter 启用后为内部 speaker claim | release 优先恢复 BT 观测 base（`base_seen=True`），否则仅移除 overlay 不写 |
| `mic_volume` | 内核/游戏 | 默认不写，仅显式 claim | 同 speaker 规则 |
| 左/右 triggers | 内核/游戏 FF | 默认不写；仅保留旧停止时 `effect_off()` 清理；显式 claim 后由本应用写 | release 只对 owned side 发 `effect_off()` 并只置该 side valid flag |
| 灯条 RGB、`led_brightness`、`player_leds`、`lightbar_setup` | 内核/游戏 | 本应用默认从不写；仅显式 claim | 全部 LED claim 释放且无其他 LED owner 时，发送仅含 `VALID_FLAG1_RELEASE_LEDS`（0x08）的报告，不把 RGB/亮度归零 |
| `mute_button_led`、`power_save_control` | BT bridge transport/mic 所有权 | 不迁入 `ControlSink` | 保持既有 `_unmute_mic_report` 等路径 |
| mic stream enable、UAC mute/volume | transport（Bridge/Engine/MicBridge） | 不迁入 `ControlSink` | 保持既有路径 |
| `audio_seq`/`seq`/stream mode | Bridge + `BtStreamPipeline` | 不迁入 `ControlSink` | 保持既有路径 |

- 字段级 claim 是授权基础：`ControlSink.write` 只接受 claim 的字段子集，未 claim
  字段直接 `ValueError`，不允许“顺手写别的字段”。
- 默认 `control_arbiter_mode='off'` 时完全保留旧行为：`Engine._apply_triggers_off()`/
  `_close_link()` 与 `BridgeBackend.stop_all()` 仍发旧 mic off + 左右 trigger off；
  旧 golden/测试不改。启用 arbiter 后停止路径改为只释放本应用 claim 的字段，
  不发全局 off。

### 2. ControlSink 接口与实现约束（`ds5/control_sink.py`，计划新增，仅标准库）

- `ControlSink` 暴露：
  - `observability`：`'bridge_bt' | 'hidraw_advisory'`；
  - `claim(fields) -> ControlClaim(token, fields, owner)`；
  - `write(claim, values, valid_flags=None) -> bool`：只允许 claim 子集；未 claim
    抛 `ValueError`；失败不修改 overlay；`valid_flags` 由字段集合自动推导，调用方
    不得手传与字段不一致的 flag；
  - `release(claim)`、`release_all()`、`snapshot()`。
- `ControlCoordinator` 为每个设备 session 实例化，**无模块全局状态**；owner 标识
  本应用/内部子模块，claim token 不可复用。
- BT 桥接 `BtControlSink`：
  - 直接调用 `BridgeBackend.control_write(...)`：在 `ioctl_lock` 内分配 4-bit
    `seq`、构造 `hidproto.bt_output(...)`、复用既有写/错误/debug 记录逻辑；
  - **不经过 `on_hid_out()`/虚拟 USB HID OUT**，不污染 `common47` base；只更新
    独立 `_control_overlay`。
- USB 直连 `HidrawControlSink`：
  - 经 `PadLink`/hidraw 写 `hidproto.usb_output(...)`，`observability='hidraw_advisory'`；
  - 明确无法观测/阻止内核并发写入，只记录本应用本地写入，不做冲突检测承诺；
  - USB observe 无法观测内核，`foreign_write_conflicts` 保持空并标记
    `kernel_observable=False`。

### 3. BT `common47` base 与 `_control_overlay` 全路径

- `common47` 只保存 kernel/pass-through base；`_control_overlay` 保存 owned 字段
  与 valid flags；`_effective_common47()` 无 overlay 时返回原 bytes 副本（逐字节
  一致），有 overlay 时以 owned 字段/flag 覆盖 base、保留 base 其余字节。
- **所有 controller-facing common 必须使用 `_effective_common47()`**：
  - `on_hid_out(report)`：解析 host common（base）→ `self.common47[:] = base`；
    计算 `effective = self._effective_common47()`；立即 `0x31` 报告使用
    `effective` 写入 `rep[3:50]`（无 overlay 时与 base 逐字节一致）；kernel valid
    flags 与 owned 字段相交且值不同 → `foreign_write_conflicts[field] += 1`；
    显式 claim 后 overlay app-wins；`bytes(common47)` 旧期望保持。
  - `stream_step()`：`common = self._effective_common47()` 传给
    `pipeline.prepare_write`；`0x32`/`0x36`/回退构造全部携带 effective；无
    overlay 时与 `bytes(self.common47)` 逐字节一致。
  - 其它 `bt_output`/`_send_bt_report` 若构造 common，必须显式使用 effective；
    `stop_all()`/`release_all()` 期间的 release/control 报告同样经
    `control_write` 使用 effective overlay，不另构造 base common；mic 控制报告
    不受影响；`debug_metrics`/`observe` 不新增键。
- `BridgeBackend.control_write(...)`：在 `ioctl_lock` 内完成 4-bit seq、
  `hidproto.bt_output`、BT 写入/debug/错误记录；只接受已 claim 字段，不改
  `common47` base，只更新 `_control_overlay`；`BridgeBackend` 私有 `_observe_lock`
  保护 observe 计数/app intent，锁序固定 `ioctl_lock -> self.lock ->
  _observe_lock`，不反向嵌套。

### 4. `control_arbiter_mode='off'|'observe'|'enforce'`（配置键，默认 `'off'`）

- **`off`**：完全保留旧行为：无 wrapper、无 coordinator、无 overlay；所有输出
  路径逐字节不变。
- **`observe`**（ADR-0003 的第一阶段“旁路观测”）：
  - 不改变任何输出：不 redirect write、不生成 overlay、不跳过旧 trigger off。
  - BT：`ObservedLink` 包装 `PadLink`（委托全部方法；`send_output` 先解析 report
    的 common 字段/valid flags 记录为“app 写入意图”，再原样转发，不改变字节/
    时序）；桥接场景同时在发送前调用 `bridge.note_app_control_write(fields,
    values, valid_flags)`（仅内存记录，不加锁写设备）。
  - `on_hid_out(report)` 仍只用 base 更新 common47 与立即 `0x31`；随后将 host
    common 字段与最近 `app_intent` 比较：同一字段的值/flag 与 app 意图不一致 →
    `foreign_write_conflicts[field] += 1`。此语义明确称为 **host-side differing
    write**：BT 下无法严格区分 kernel 与其他 host 写入，不得宣称精确 kernel
    归因；app 自己的写入经虚拟 USB 到达 `on_hid_out` 且与意图一致时不计冲突。
  - USB：仅包装旧输出记录 app 字段；`kernel_observable=False`，冲突保持空；
    旧非 arbiter transport 字段（mic/power 等，不在 claim 集）不计入 app intent。
  - 观察面经 `ControlCoordinator.snapshot()`/`RuntimeStatus.telemetry()['control']`
    暴露，不扩 17/9/六视图。
- **`enforce`**（接管）：
  - 启用 app 控制只走 `ControlSink` 直连 backend；**不安装 `ObservedLink`**，
    避免重复/覆盖 intent；on_hid_out 视为 kernel/pass-through，冲突归因精确。
  - Engine `_close_link()`：存在 coordinator 时调用
    `coordinator.release_all()`，不调用旧 `_apply_triggers_off()`；
    observe/off 仍调旧 `_apply_triggers_off()`。
  - `BridgeBackend.stop_all()`：线程 join 后、旧清理前若 enforce →
    `coordinator.release_all()`（无 claim 时零写），随后执行原清理但**跳过旧无条件
    trigger off**；observe/off 完全保留旧 mic off + 左右 trigger off。
  - `_apply_speaker` 迁移为内部 speaker claim 经 `ControlSink`；默认关闭时仍走旧
    `link.send_output()`。
  - Engine/BT 共用 backend coordinator；USB 直连由 Engine 创建
    `ControlCoordinator(HidrawControlSink(link))`。

### 5. P2-09 规范门禁与范围

- 仓库中可查证的扳机效果只有 `effect_off() = [0x05] + 10×0`；feedback / resistance /
  weapon / bow / vibration 等模式的布局与过渡字节**未核实**，禁止猜测或编造命名
  API。
- 0.4.0 只内置 `effect_off()`；`TriggerPayload` 只接受调用方传入的**原始 11
  字节**并校验长度/字节范围（0..255），不解释模式语义；未核实模式不提供命名
  API；路线图“常见效果模式覆盖”保持原 checkbox `[ ]`。
- 灯效按第 1 节矩阵字段/valid flag/释放架构实现，不提供未核实语义的灯效脚本
  编排器。
- `LightState` 为冻结 dataclass（`ds5/control_sink.py`），`MISSING` 表示不写：
  - `lightbar_rgb: tuple(r,g,b)` 各 0..255 或 `MISSING` → `VALID_FLAG1_LIGHTBAR_CONTROL`（0x04）；
  - `led_brightness: int 0..255` 或 `MISSING` → `VALID_FLAG1_LIGHTBAR_CONTROL`（0x04）；
  - `player_leds: int 0..31` 或 `MISSING` → `VALID_FLAG1_PLAYER_LEDS`（0x10）；
  - `lightbar_setup: int 0..255` 或 `MISSING`（原始字节，不解释语义）→
    `VALID_FLAG2_LIGHTBAR_SETUP`（0x02）。
  - `as_dict` 可序列化，支持相等/哈希；越界/未知字段/未 claim 拒绝。
  - 单个 LED 子字段释放不单独发写，留待 LED 组释放；释放后无任何 LED owner →
    仅含 `VALID_FLAG1_RELEASE_LEDS`（0x08）的报告（其他字段/flag 为 0，不把
    RGB/亮度归零）。
- Speaker/headphone volume/`audio_control`/`audio_control2` 值域 0..255；
  `base_seen` 每字段布尔仅在 `on_hid_out`/base common 收到该字段 valid flag 时
  置位（不会因 app overlay 写置位），backend 重建/设备重连清空；release 仅在
  `base_seen=True` 时发 base 值+flag 恢复，否则仅移除 overlay 不写；release 不
  自动清 base flags。
- 字段到 `hidproto` flag：`headphone_volume` → flag0 0x10；`speaker_volume` →
  flag0 0x20；`mic_volume` → flag0 0x40；`audio_control` → flag0 0x80；
  `audio_control2` → flag1 0x80；`lightbar_rgb`/`led_brightness` → flag1 0x04；
  `player_leds` → flag1 0x10；`lightbar_setup` → flag2 0x02；`trigger_left`/
  `trigger_right` 各自 claim 与对应 flag0 0x08/0x04。
- `_unmute_mic_report`（mic/power valid flags）与 overlay/claim 交错：其只带
  mic/power flags，不改变 overlay 字段；测试确认 owned 字段不被清。
- `ControlTaskScheduler`：由 Engine `_tick` 以约 20 ms 显式注入 clock 驱动，
  明确为 **host control 粒度**，任务切换在下一 tick 生效，不宣称样本级；覆盖
  任务开始/结束/取消重算/释放栈，取消幂等，只经 `ControlSink` 写。
- **无外部 wire（仅限 P2-09 控制任务）**：P2-09 控制任务在 0.4.0 不扩事件
  服务/TCP/CLI 外部协议，只提供本地 API（Engine/ControlCoordinator/CLI 可选
  状态读取）；**ADR-0016 的 0.3.11 向后兼容可选 `due_sample`/`capabilities`
  是 0.4.0 范围唯一协议字段扩展**（默认 `event_scheduler_enabled=False`
  不广告、旧形状逐字兼容），不属于控制任务 wire。未来若为控制任务暴露 wire，
  需另立 capability/版本/限流/所有权 ADR。
- 进程异常退出**无看门狗**：依赖 OS 关闭句柄与设备自身/后续 stop 清理；不承诺
  断电级恢复；文档明写。

### 6. 释放、有界重试与生命周期

- `ControlCoordinator.release_all(max_attempts=2, retry_delay_ms=5)`：
  - 对每个未释放 claim 调 `ControlSink.release(claim)`；失败记录
    `ReleaseFailure(claim, error, attempts)` 并保留 claim；在资源未关闭
    （`backend._resources_closed` 为 False）时按 `retry_delay_ms`（锁外）重试，
    最多 `max_attempts` 次；成功则移除 claim；
  - 返回 `ReleaseReport(succeeded, failed, attempts)`；单个失败不抛异常中断其余
    claim；提供 `release_pending()` 供调用方在 stop 前手动重试；资源已关闭时
    返回失败报告。
- `BridgeBackend.control_write(...)` 禁用条件检查 `self._resources_closed`
  （`_finish_close` 之后），**不是** `self.stop`；因此 `stop_all()` 置 `stop` 后、
  `_finish_close` 前的 `release_all()` 仍可写释放报告。
- `stop_all()` 与重复停止：
  - 线程 join 后确定 `run_cleanup`；enforce：先
    `release_all(max_attempts=2, retry_delay_ms=5)`（失败不阻止清理），继续原清理
    （mic reset/mic off 等）但跳过旧左右 trigger off，最后 `_finish_close()` 置
    `_resources_closed=True`；
  - `_cleanup_done` 保护只清理/释放一次；`release_all()` 幂等（成功即移除 claim，
    失败保留）；
  - 两次仍失败：不阻止清理/关闭；claim 保留并在 snapshot 标记 `pending_unreleased`；
    `_finish_close` 后 `control_write` 拒绝、`release_pending()` 返回失败；
    **best-effort 有界重试，关闭后未释放 claim 仅上报，不再自动重试**。
  - 停止顺序：Bridge 先停释放全部 claims，Engine 后 `_close_link` 无 claim 零写；
    Engine 先停同理，Bridge stop_all 无 claim 零写并跳过旧 off；不重复。
  - stop 后不再接受普通 `ControlSink.write`（返回 False/`closed`），release 例外。
- 观察快照固定 schema（`ControlCoordinator.snapshot()`）：
  `mode`、`claims`（字段名/owner）、`foreign_write_conflicts`（字段→count）、
  `pending_unreleased`、`release_failures`（`{fields:[...], attempts:int,
  error_code:str, error_message:str, last_attempt_monotonic:float}` 的列表）；
  `error_message` 截断/脱敏，不含原始身份。同一 schema 经
  `RuntimeStatus.telemetry()['control']` 与 `Engine.control_status()` 暴露；
  17 键 `debug_metrics()`、9 键 `Bridge.observe()`、六视图不变。
- 任务/字段冲突计数经 `ControlCoordinator.snapshot()` 与
  `RuntimeStatus.telemetry()['control']` 暴露。

## 验收标准（分层）

### 离线验收（0.4.0 目标）

- [ ] 逐字段所有权矩阵测试：默认 owner、claim 子集/未 claim 拒绝、越界/未知
  字段拒绝、valid flag 自动推导、字段→flag 映射。
- [ ] `control_arbiter_mode='off'` 下所有旧路径（Engine `_close_link`/
  `_apply_triggers_off`、`BridgeBackend.stop_all`、`on_hid_out`、`stream_step`、
  `_apply_speaker`）与 v0.3.8 逐字节一致；旧 golden 不变。
- [ ] `observe`：输出与 off 逐字节一致；`ObservedLink` 不改字节/时序；app 意图
  匹配 `on_hid_out` 不计冲突，不同 host 写入计 `foreign_write_conflicts`（明确
  host-side differing write 语义）；USB `kernel_observable=False`；并发控制线程
  note + backend 线程 `on_hid_out` 无异常/计数一致/快照可读；enforce 不安装
  `ObservedLink`。
- [ ] `enforce`：BT overlay 全路径（on_hid_out 即时 `0x31`、`stream_step`
  `0x32`/`0x36`/回退）使用 `_effective_common47()`；无 overlay 逐字节一致；
  overlay 覆盖 owned 字段且保留 base 其余字节；`control_write` 在 `ioctl_lock`
  内且不污染 `common47`；kernel/app 冲突计数正确（BT 精确、USB advisory）。
- [ ] USB `HidrawControlSink`：经 `PadLink`/`hidproto.usb_output`，仅记录本地
  写入，不承诺冲突检测。
- [ ] `LightState` 全字段/越界/相等哈希/序列化；LED 组释放仅发
  `VALID_FLAG1_RELEASE_LEDS`；trigger release 只对 owned side 发
  `effect_off()` + 对应 flag；speaker 等字段 `base_seen` 恢复/仅移除 overlay；
  单 LED 子字段释放不单独写。
- [ ] `TriggerPayload` 仅校验 11 字节长度/范围；`effect_off()` 唯一内置效果；
  未核实模式无命名 API；P2-09 路线图“常见效果模式覆盖”保持 `[ ]`。
- [ ] `ControlTaskScheduler` 20 ms fake clock：任务开始/结束/取消重算/释放栈、
  取消幂等、只经 ControlSink；不宣称样本级；无看门狗行为文档断言。
- [ ] 释放/生命周期：第一次失败第二次成功；两次失败仍完成清理、snapshot
  `pending_unreleased`、`_finish_close` 后 write/`release_pending` 拒绝；重复
  stop 无额外写/无死锁；bridge-first/engine-first/无 claim 零写；release 失败
  不中断其余；`_unmute_mic_report` 与 overlay 交错不覆盖 owned 字段。
- [ ] 快照固定键集合；`error_message` 截断/脱敏；`RuntimeStatus.telemetry()
  ['control']` 与 `Engine.control_status()` 同 schema；17/9/六视图不变。
- [ ] P2-09 控制任务 0.4.0 无外部 wire/TCP 扩展（ADR-0016 的 0.3.11 可选
  `due_sample`/`capabilities` 除外）；本地 API 测试；默认 off 路径完整回归。

### 真机验收（hardware pending，0.4.0 不勾选）

- [ ] BT 虚拟 USB 下真实内核/游戏写入与 `enforce` app claim 共存，捕获真实模式
  字节并确认无意外覆盖。
- [ ] USB 直连 `hidraw_advisory` 与内核 `hid-playstation` 并发写入的真实行为记录；
  明确本应用无法阻止/观测内核并发写。
- [ ] 真实手柄灯效/扳机释放后游戏/内核状态不被误清；长时间游戏 FF + 灯效 + 触觉
  并发无冲突/爆音。
- [ ] 进程异常退出/断连后依赖 OS 关闭句柄与设备清理的恢复行为确认。

## 迁移与回退

- 新增 `control_arbiter_mode` 配置键（默认 `'off'`，属于 `OPT_IN_DEFAULTS`/
  `CONFIG_SCHEMA`，见 ADR-0015）；旧配置/旧 CLI/旧 UI 默认不启用 arbiter。
- `ControlSink`/overlay/`ObservedLink` 均为旁路实现：`off` 下不创建
  coordinator/overlay/wrapper；任何模式变更可通过配置回退 `'off'` 恢复旧字节
  行为。
- 旧 `_apply_triggers_off()` 保留供默认路径；旧 `_unmute_mic_report`/mic/
  power/UAC/seq 所有权不迁移，避免回归。
- P2-09 命名效果模式不进入 0.4.0；未来获得可验证协议资料后另立新 ADR 扩展
  `TriggerPayload` 语义或模式表，不改本 ADR 的默认所有权边界。

## 风险与未验证项

- BT `observe` 只能归因“host-side differing write”，无法严格分离内核与其他
  host/daemon 写入；该局限已写入文档与验收，不夸大。
- USB hidraw 无法观测/阻止内核并发写，`enforce` 的 USB 控制可能仍与内核竞争；
  真机共存行为待验证。
- `ControlTaskScheduler` 为 20 ms host tick，不保证样本级；任务切换时序与真实
  游戏 FF 的交互待真机。
- 进程异常退出无看门狗/断电级恢复承诺；释放失败在关闭后仅上报。
- `LightState` 中 `lightbar_setup` 仅透传原始字节，不解释语义；真机灯效表现待
  验证。
- 扳机非 off 模式协议未核实，0.4.0 不提供；若后续接入真实资料需重新评审。

## 参考

- `ds5/triggers.py`（`effect_off`）、`ds5/engine.py`（`_apply_triggers_off`、
  `_close_link`、`_apply_speaker`）、`ds5/bridge.py`（`on_hid_out`、
  `stream_step`、`stop_all`、`common47`）、`ds5/hidproto.py`（`VALID_FLAG*`、
  `bt_output`、`usb_output`）、`ds5/hidproto.py` 字段偏移
- 计划新增：`ds5/control_sink.py`
- `docs/adr/0003-output-arbitration.md`、`docs/adr/0005-bt-stream-pipeline-boundary.md`、
  `docs/adr/0006-runtime-status-projection.md`、`docs/adr/0012-v040-offline-acceptance-device-identity-capabilities.md`
- `docs/roadmap-issues.md`（P0-04、P2-09）

## 实现状态（0.3.12，P0-04b 离线部分）

- **ControlSink 与协调器（`ds5/control_sink.py`，新增）**：
  - `ControlClaim`、`TriggerPayload`（仅校验/透传原始 11 字节，不解释模式）、
    `LightState`（`lightbar_rgb`/`led_brightness`/`player_leds`/
    `lightbar_setup` + `MISSING`）、`ControlSink` ABC、`MemoryControlSink`/
    `BtControlSink`/`HidrawControlSink`（USB
    `observability='hidraw_advisory'`、`kernel_observable=False`）。
  - `ControlCoordinator`：支持 `off`/`observe`/`enforce`；`claim` 重叠拒绝、
    token 不复用、`write` 仅允许 claim 子集并校验 valid flags、失败不污染
    overlay；`release` 触发单侧 `effect_off()`、LED 组释放
    `VALID_FLAG1_RELEASE_LEDS`（0x08）、speaker 等字段按 `base_seen` 恢复；
    有界重试
    `release_all(max_attempts=2, retry_delay_ms=5)` / `release_pending`；
    `snapshot()` 固定 schema（`mode`/`claims`/`foreign_write_conflicts`/
    `pending_unreleased`/`release_failures`），失败信息截断/脱敏。
- **BridgeBackend（`ds5/bridge.py`）**：`control_arbiter_mode`
  `off`/`observe`/`enforce` 与 `configure_control_arbiter`；enforce 下
  `control_write`/`_control_overlay`/`_effective_common47()` 覆盖
  `on_hid_out` 即时 `0x31`、`stream_step` `prepare_write` 与 fallback 全路径；
  observe 经 `note_app_control_write` + `_observe_lock` 记录 host-side
  differing write（不宣称精确 kernel 归因）；`stop_all` 在 enforce 先
  `release_all` 再清理并跳过旧左右 trigger off，off/observe 保持旧 mic off
  + trigger off；`_cleanup_done`/`_finish_close` 后拒绝写入；`Bridge` 委托
  `control_snapshot`/`control_status`/`note_app_control_write`；`observe()` 9
  键与 `debug_metrics()` 17 键不变。
- **Engine（`ds5/engine.py`）**：创建 Bridge 时传 `control_arbiter_mode`
  （旧 fake 签名回退）；USB enforce 创建 `HidrawControlSink` coordinator；
  observe 安装 `ObservedLink` 记录 intent 并原样转发（输出字节不变）；
  enforce `_apply_speaker` 经内部 speaker claim；`_close_link` 在 enforce
  `release_all` 且不发旧 trigger off，off/observe 旧行为逐字保持；新增
  `control_status()`/`control_snapshot()`；`RuntimeStatus.telemetry()['control']`
  提供固定默认 schema 并保留未知键（17/9/六视图/`SCHEMA_VERSION=1` 不变）；
  默认 `control_arbiter_mode='off'` 零变化。
- **测试与范围**：新增 `tests/test_control_sink.py`、
  `tests/test_control_sink_lifecycle.py`、
  `tests/test_control_observe_bt_app_intent.py`、
  `tests/test_bridge_control_paths.py`、`tests/test_wave3_engine_integration.py`
  （38 项）与 `tests/test_runtime_status.py` 控制快照用例；旧默认路径/旧
  golden/键集合不变。全量 unittest **2009 tests OK（skipped=5；本机 venv
  复跑 skipped=13，差异为 PyGObject/可选硬件 smoke 跳过）**，
  `git diff --check` 通过。**P0-04 离线部分至此完成（P0-04a + P0-04b）**；真机
  并发/内核 FF/灯效/扳机共存仍 pending；P2-09 控制任务/灯效/扳机 raw payload
  调度在 0.3.12 当时仍待 Wave4 实现（历史状态；控制任务调度已在 0.3.13 实现
  离线部分，见下节）。本 ADR 状态保持 Proposed，原验收 checkbox 保持
  `[ ]`。

## 实现状态（0.3.13，P2-09 控制任务调度离线部分）

- **新增/改动文件**：新增 `ds5/control_tasks.py`（`ControlTaskError`、
  `TaskStep`、`ControlTaskSpec`、`TaskStartResult`、
  `ControlTaskScheduler`）；`ds5/control_sink.py` 新增只读
  `ControlCoordinator.claim_active(claim)`；`ds5/engine.py` 接入
  scheduler 与控制任务 API；新增测试 `tests/test_control_tasks.py`、
  `tests/test_wave4_control_engine_integration.py`。
- **ControlTaskScheduler 接入 Engine（冻结）**：
  - 仅在 `control_arbiter_mode='enforce'` 且存在 coordinator 时惰性创建
    （`control_task_start` 首次创建；`off`/`observe`/无 coordinator 不创建、
    不写、不写设备）；coordinator 变更/关闭/停止时丢弃旧 scheduler 与任务，
    不迁移到新 coordinator。
  - `Engine._tick` 约 20 ms host tick 调用 `scheduler.tick()`（显式 clock
    取 `self._routing.clock`，否则 `time.monotonic`）；任务开始只 claim 全部
    声明字段，首次 tick 立即写入 `at_ms=0` 步骤（`start()` 本身不写设备）；
    明确为 host control 粒度，不宣称样本级。
  - 步骤值先经 `control_sink.normalize_write_values` 校验且仅允许 claim
    子集；重复 task_id、字段重叠冲突、任务数上限、非 enforce 明确返回稳定
    错误码且不产生半状态。
  - `cancel()` 标记后下一 tick 释放（幂等）；`cancel_all()/shutdown()` 以
    LIFO 释放且**只释放本 scheduler 自有 claim**，不调用 coordinator 全局
    `release_all()`/`release_pending()`；释放失败仅保留自有 claim 在
    release stack 重试；外部释放（如 Bridge `stop_all()`）使 claim 失活时
    经 `claim_active()` 检测为 stale，不再写设备、计 `stale_claims` 并报
    `control_task_stale_claim`；Bridge 先停后 Engine tick 零写入。
  - `tick()` 异常隔离：单任务推进/写入/释放异常被捕获记录
    （`control_task_tick_error`/`control_task_write_failed`/
    `control_task_release_failed` 等）并清理或保留待释放，不向
    `Engine._tick` 抛出；Engine 调用处再包裹防御。
  - task_id 规则：1..64 字符，仅 ASCII `[A-Za-z0-9_.:-]`；非法或被篡改的
    spec 在 claim 前拒绝（`control_task_invalid_id`），不生成任务/claim。
  - 不新增控制任务外部 wire/TCP/CLI/事件服务协议（ADR-0016 的 0.3.11 可选
    `due_sample`/`capabilities` 为 0.4.0 范围唯一向后兼容协议字段，默认不
    广告、旧形状兼容）；无看门狗（进程异常退出依赖 OS 关闭句柄与既有清理
    路径，不承诺断电级恢复）；调度器本身不创建线程。
- **Engine API 固定结构（冻结）**：
  - `control_task_start(spec)` 返回固定 4 键
    `{'ok', 'task_id', 'error', 'message'}`；非 enforce 返回
    `control_mode_not_enforce`，无 scheduler 返回
    `control_task_unavailable`，scheduler 错误码（`control_task_conflict`/
    `control_task_duplicate`/`control_task_invalid_id` 等）原样透传。
  - `control_task_cancel(task_id) -> bool`；
    `control_task_cancel_all() -> None`；`control_task_status()` 固定键
    `available, enabled, mode, active_tasks, pending_release, errors,
    last_error_code, counters`；`counters` 固定 7 键 `started, cancelled,
    finished, writes, releases, release_failures, stale_claims`；任务项固定
    `task_id/fields/owner`；无 scheduler 时返回固定零值状态并保留 mode；
    每次调用返回独立副本，外部修改不污染内部状态。
- **P2-09 规范门禁不变**：未核实扳机模式（feedback/resistance/weapon/bow/
  vibration 等）仍无命名 API；唯一内置效果为
  `triggers.effect_off() = [0x05] + 10×0`，其余只接受调用方原始 11 字节
  （长度/字节范围校验，不解释语义）；路线图“常见效果模式覆盖”保持
  `[ ]`。
- **测试与范围（0.3.13）**：`tests/test_control_tasks.py` 与
  `tests/test_wave4_control_engine_integration.py` 覆盖 20 ms fake clock、
  首 tick `at_ms=0`、多步/时长、LIFO 释放、取消幂等、claim 冲突/上限、
  写/释放失败重试（仅自有 claim）、Bridge-first stale、coordinator 切换
  不迁移、tick 异常隔离、固定状态 schema、无未核实命名 API 等。全量
  unittest **2379 tests OK（skipped=5）**；`git diff --check` 通过。原验收
  checkbox 保持 `[ ]`；真机灯效/扳机共存、内核 FF 冲突与异常退出恢复仍
  pending；本 ADR 状态保持 Proposed。

## 实现状态（0.4.0，Wave5 最终状态）

- **P0-04b 离线完成（0.3.12）与 P2-09 控制任务离线部分（0.3.13）**：按本
  ADR 落地 `ControlSink`/`ControlCoordinator`/`off|observe|enforce`/
  `ControlTaskScheduler`/Engine API 与固定快照 schema；默认
  `control_arbiter_mode='off'`，旧停止 trigger-off、默认路径/旧配置/旧
  RuntimeStatus/Bridge schema 无回归（Wave5 只读审计确认）。
- **P2-09 验收结论**：离线控制任务/所有权部分完成，但原“常见效果模式覆盖”
  未达成——未核实扳机模式无命名 API，仅内置 `effect_off()` 与调用方原始
  11 字节 payload；真机灯效/扳机共存、内核/FF 冲突、真实模式字节 capture
  与异常退出/断连恢复仍 hardware pending；原验收 checkbox 保持 `[ ]`。
- **外部协议边界**：0.4.0 不扩控制任务外部 wire/TCP/CLI/事件服务协议；
  ADR-0016 的 0.3.11 可选 `due_sample`/`capabilities` 是 0.4.0 范围唯一可选
  wire 扩展（默认 `event_scheduler_enabled=False` 不广告、旧形状逐字兼容）。
- **状态**：本 ADR 保持 Proposed；原验收 checkbox 全部保持 `[ ]`；0.4.0 =
  offline foundation + opt-in，不是 issue-complete。
