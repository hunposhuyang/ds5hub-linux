# ADR-0003: 输出调度与来源仲裁

- 状态：Proposed
- 日期：2026-12-23
- 关联路线图：P0-04 统一输出调度器、P2-09 自适应扳机与灯效引擎、P2-10 多手柄与能力模型
- 决策者：待评审

## 背景与问题

当前有四类东西在争夺手柄输出：

1. 系统音频触觉 DSP（`HapticEngine`）；
2. 事件合成层（`HapticMixer`/`HapticSynth`）；
3. 未来从游戏原生链路进入的触觉波形（USB 4 声道直通或 PC 游戏原生输出）；
4. 内核 `hid-playstation` 的 FF 震动/自适应扳机/灯效，以及本应用写入的扬声器/麦克风/
   扳机清理报文（`PadLink.send_output`、`BridgeBackend.on_hid_out`、`triggers.py`）。

现状是谁最后写输出谁生效：例如音频触觉与事件层在 `_process_block` 里混合，但未来
原生游戏波形、内核 FF、灯效/扳机控制一旦并行，就没有优先级、所有权和冲突规则；
`triggers.effect_off()` 也会在关闭链路时直接覆盖输出。官方骨架里触觉、扬声器、
自适应扳机、灯效属于同一输出管线，由游戏统一编排。

## 现状基线

- `ds5/engine.py` `_process_block`/`_write_audio`：DSP → mixer → 写入 4 声道；
- `ds5/bridge.py` `on_iso_out`/`on_hid_out`：处理主机写入的音频/输出报告；
- `ds5/triggers.py`：仅 `effect_off()`；`ds5/hidproto.py` 已有灯条/玩家灯/扳机字段
  但无统一写入层；
- 需要在 ADR-0001 波形总线落地后统一仲裁。

## 候选方案

### 方案 A：单一输出调度器 + 显式来源优先级（推荐）

- 所有来源统一产出样本块/输出字段并带优先级与时间戳，由 `OutputArbiter`（或扩展后的
  调度器）在样本时钟上混合/仲裁：
  - 触觉通道：原生波形直通 > 事件强调 > 音频 DSP > 系统保留（优先级可由配置/场景
    调整；冲突时按规则混合或让位并淡出，不硬切）。
  - 扬声器/耳机：系统输出与手柄音效/事件音效按来源混合，保持触觉/扬声器延迟一致。
  - 控制字段（灯效/扳机/音量/电源）：明确唯一所有者；本应用默认不覆盖内核/游戏
    已持有的字段，除非用户显式启用本应用的灯效/扳机编排。
- 提供“只读观测 + 测试注入”模式，避免与内核 `hid-playstation` 抢写。

### 方案 B：继续分层覆写

- 每个模块直接写设备。实现快，但冲突不可预测，否决。

### 方案 C：独占设备（本应用接管所有输出）

- 本应用独占 hidraw 并转发所有字段。控制力强，但与内核驱动/游戏集成冲突大，风险高；
  仅作为未来“全托管模式”候选。

## 决策

采用**方案 A**：先定义输出资源的字段级所有权表与来源优先级矩阵，在 ADR-0001 的
波形总线上实现仲裁层；默认保持现有行为（DSP+事件混合、扳机/灯效不主动写入），新能力
以开关加入。自适应扳机/灯效的写入编排在 P2 实现前必须经过本 ADR 的仲裁接口。

## 验收标准（可测量）

- [ ] 定义并测试字段所有权与来源优先级矩阵（触觉、扬声器、扳机、灯效、音频控制）。
- [ ] 多来源同时活跃时输出确定、无越界/覆盖：有离线确定性测试。
- [ ] 用户未启用本应用灯效/扳机控制时，不覆盖内核/游戏写入（实机验证）。
- [ ] 切换来源/优先级切换无爆音、无直流跳变（淡入淡出）。
- [ ] 关闭链路/停止引擎时按明确规则释放资源，不误清游戏/内核状态。

## 不做范围

- 不在本 ADR 内实现具体扳机效果/灯效素材编排（P2 另立 ADR/Issue）。
- 不改变现有 `event_proto` 外部协议字段的必填语义（只做可选扩展）。

## 迁移与回退

仲裁层先旁路观测（只记录不改变输出）→ 只接管事件/DSP 混合 → 逐步接入原生波形与
扬声器同步 → P2 接入控制字段。每步可通过配置回退旧路径。

## 风险与未验证项

- 内核 `hid-playstation` 对灯效/FF/扳机的输出请求时序与所有权行为需实机确认。
- 多手柄场景（P2-10）需要把仲裁器从单实例扩展为按设备会话；当前不实现。

## 参考

- `ds5/engine.py`、`ds5/bridge.py`、`ds5/hidproto.py`、`ds5/triggers.py`
- `docs/adr/0001-haptic-waveform-bus.md`

## 更新（0.3.9，见 ADR-0013）

- **仲裁模式落地定义**：新增配置 `control_arbiter_mode='off'|'observe'|'enforce'`
  （默认 `'off'`，位于 `OPT_IN_DEFAULTS`/`CONFIG_SCHEMA`）。`off` 完全保留
  v0.3.8 旧路径（含 `Engine._apply_triggers_off()`/`_close_link()` 与
  `BridgeBackend.stop_all()` 的旧 mic off+左右 trigger off）；`observe` 为旁路
  观测（输出逐字节不变，记录 app intent 与 host-side differing write）；`enforce`
  才经 `ControlSink` 接管并按字段释放 claim。详见
  [ADR-0013](0013-output-ownership-control-sink-p2-09.md)。
- 字段级所有权矩阵、`ControlSink` 接口（`claim/write/release/release_all/
  snapshot` 与 `observability`）、BT `common47` base + `_control_overlay` /
  `_effective_common47()` 全路径（`on_hid_out` 即时 `0x31`、`stream_step`、
  `0x32/0x36` 回退）、`LightState`/valid flags/`VALID_FLAG1_RELEASE_LEDS` 释放、
  `ControlTaskScheduler` 20 ms host tick、有界释放重试与快照 schema 以 ADR-0013
  为准。
- **观测边界**：BT `observe` 的冲突计数是“host-side differing write”，无法
  严格区分 kernel 与其他 host 写入；USB `HidrawControlSink` 为
  `hidraw_advisory`，无法观测/阻止 kernel 并发写，`foreign_write_conflicts`
  保持空并标记 `kernel_observable=False`。
- **P2-09 规范门禁**：仓库仅能查证 `triggers.effect_off()`（`[0x05]+10×0`）；
  feedback/resistance/weapon/bow/vibration 等模式字节未核实，0.4.0 不猜测/
  不提供命名 API；trigger 写入只接受调用方原始 11 字节 `TriggerPayload`
  （仅长度/字节范围校验）。原验收中“常见效果模式覆盖”保持未勾选；真机模式
  字节捕获/内核共存 pending。
