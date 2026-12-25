# v0.5+ 架构路线图：一条主线、三层能力、三个阶段

- 状态：Draft（架构主线规划）
- 日期：2026-12-25
- 关联 ADR：[ADR-0019](adr/0019-architecture-mainline-realtime-core-program-intent.md)
- 关联 PRD：[v0.5+ 架构主线 PRD](prd/v0.5-architecture-mainline.md)
- 总跟踪：[#14](https://github.com/hunposhuyang/ds5hub-linux/issues/14)
- 关联基线：[v0.4.0 Issue 清单](roadmap-issues.md)（v0.4.0 进度、验收口径与
  checkbox 保持不变）

> **口径声明**：本路线图是 v0.5+ 的规划与依赖视图，不是 issue-complete。
> 当前代码仍为 v0.4.0 状态，阶段一尚未实现；阶段二/三是有条件目标态。所有
> 真机/听感项保持 **hardware pending**，不把离线/模型值宣称为硬件达标。

## 视图与目标

- **视图**：一条主线（实时核心 → 统一执行计划 → 结构化意图）、三层能力、
  三个阶段；旧默认路径冻结为 `LegacyProgram`/Legacy adapter，保证任何阶段
  都可回退。
- **目标**：
  1. 先完成阶段一实时基础层（#15–#19），降低变化扩散半径，建立可测 seam、
    时钟/呈现映射、单一最终 limiter/provenance、设备事实单源与外部契约基线；
     不改变旧默认，不新增原生实现/wire/创作 DSL。
  2. 阶段二只在阶段一与 B1 PoC 证明存在真实性能/确定性缺口并获用户运行时
     拍板后进入；只编译现有能力，不做 Score DSL/编辑器；旧默认 Python 路径
     冻结为 `LegacyProgram`，新路径用确定性参考输出 + 容差，不承诺原生
     bit-exact。
  3. 阶段三只在具体游戏/引擎/模拟器/工具目标与本地接口策略拍板后做垂直
     切片；系统音频只作带 `provenance=inferred` 的兜底，未核实扳机/灯效字节
     不猜。
  4. 多设备 P2-10 Stage B/C 后置；只在接口保留 `device_id`/`session_id`，
     不预做 CellMesh/lease/每设备进程隔离。

## 原则

- **一条主线、三层三阶段**：阶段一地基、阶段二执行升级、阶段三意图入口是
  同一主线的层与阶段，不是三个独立项目；每层设进入/退出条件与用户决策门。
- **需求改一处**：关注变化扩散半径；新型号/固件/能力/配置/limits/延迟参数
  的变更应集中到 `DeviceModel`/派生 schema/适配器，不应扩散到 Engine 多处
  分支；新事件/素材/补偿/cue 应通过 Program 映射而非改渲染热路径。
- **Source of truth / 派生 / 时间 / 所有权**：
  - 单一事实来源（0x20 解析、设备型号/能力、配置默认/边界、limits、延迟
    常量、事件目录），其余由 schema/编译派生，不并存平行表。
  - 时间语义显式：host 48k、USB/UAC/PipeWire、BT 45k/Opus/3k、系统音频采集
    与控制 tick 通过 `ClockFederation`/`PresentationMap` 关联；未建立映射前
    不声称绝对呈现样本。
  - 所有权明确：样本域由 `RenderCore` 单所有者；控制字段按
    `ControlCoordinator`/`ControlSink` claim/释放；输出链有唯一最终 limiter
    与处理 provenance。
- **性能是准入门槛**：热路径无 Config 锁、无 I/O、无阻塞等待、稳态零异常
  分配；性能不达标不能谈体验优化，但达标也不等于游戏手感/听感达标。
- **约束 ≠ 体验**：不爆音/低延迟/无丢帧是底线；听感、同步手感、功耗/热与
  游戏共存必须 L2/L3 真机/人工证据。
- **证据分级与 fail-closed**：L0 离线确定性 → L1 仿真/模拟硬件 → L2 真机
  USB/BT → L3 人工听感/A-B；`measured=False`/`pending_hardware` 不得被文档/
  状态改写为达标；隐私/身份/固件/控制字节保持 fail-closed。
- **不扩大承诺**：不承诺 Python 硬实时、静态上界=墙钟证明、epoch ring 消除
  生命周期复杂度、原生 bit-exact；不预做多设备进程隔离；不做 Score DSL/
  编辑器；不猜未核实协议字节。

## 阶段总览

| 阶段 | 目标 | 主要交付物 | 进入条件 | 退出条件 | Blocked by | Issues / 用户决策门 |
|---|---|---|---|---|---|---|
| **阶段 0**（现状/规划基线，已完成 v0.4.0） | 冻结 v0.4.0 offline foundation + opt-in，明确问题证据与可保留资产 | v0.4.0 文档/离线基线工具；ADR-0019、本路线图、PRD；issues #14–#24 | v0.4.0 发布与离线验证完成 | 规划文档与 issue 依赖建档，旧默认/旧验收口径保持不变，7 个开放问题记录在案 | 无 | [#14](https://github.com/hunposhuyang/ds5hub-linux/issues/14) 总跟踪（规划）；[#15](https://github.com/hunposhuyang/ds5hub-linux/issues/15)–[#24](https://github.com/hunposhuyang/ds5hub-linux/issues/24) 已建档；决策门：仅记录问题，无运行时拍板 |
| **阶段一 · 实时基础层**（先做，规划中） | 拆 Engine 聚合，建立单设备实时核心 seam、统一时钟/呈现、单一最终 limiter + provenance、DeviceModel/Session 单源、冻结旧契约与真实基线 | A1 RenderCore/RenderPlan seam；A2 ClockFederation/PresentationMap；A3 输出链收敛；A4 DeviceModel/DeviceSession 与 0x20/能力/配置单源；A5 外部契约/真实基线/模块处置表 | 阶段 0 完成；维护者确认阶段一范围（不改旧默认、不新增原生/wire/创作 DSL/多设备进程隔离） | #15–#19 离线/仿真验收通过；旧默认 golden/逐样本/逐字节零回归；热路径守卫通过；外部契约测试与真实环境基线记录；模块处置/退役条件与白盒退役计划文档化；真机项明确 pending | 建议 #19 先于/并行 #15；#15–#19 同阶段，无互相 blocked-by | [#15](https://github.com/hunposhuyang/ds5hub-linux/issues/15) A1、[#16](https://github.com/hunposhuyang/ds5hub-linux/issues/16) A2、[#17](https://github.com/hunposhuyang/ds5hub-linux/issues/17) A3、[#18](https://github.com/hunposhuyang/ds5hub-linux/issues/18) A4、[#19](https://github.com/hunposhuyang/ds5hub-linux/issues/19) A5；用户可在阶段一期间澄清 Q2/Q6 接口约束 |
| **阶段二 · 统一执行层**（有条件目标态） | 在真实性能缺口与运行时拍板后，以类型化 Program IR 统一执行现有能力，按垂直链迁移并退役旧实现 | B1 运行时 PoC 报告/决策记录（Python 软实时/原生扩展/独立 helper）；B2 Program IR/Manifest/Diagnostics/版本失效/lowering/静态资源上界；B3 五条垂直链 shadow/reference 迁移与旧路径退役 | 阶段一退出；B1 PoC 给出可测结论；用户拍板运行时/权限/兼容/性能/创作范围；#20 blocked by #15,#19 | 选定运行时与兼容/容差策略记录；IR/编译诊断/映射/热路径守卫通过；每条垂直链有 shadow/reference 与旧 golden 对比；旧实现按条件退役，不留下第三套分支；旧默认零回归；真机项 pending | [#20](https://github.com/hunposhuyang/ds5hub-linux/issues/20) blocked by #15,#19；[#21](https://github.com/hunposhuyang/ds5hub-linux/issues/21) blocked by #20；[#22](https://github.com/hunposhuyang/ds5hub-linux/issues/22) blocked by #21 | #20 B1、#21 B2、#22 B3；用户决策门：Q1（运行时/权限）、Q2（兼容精确度）、Q4（性能目标）、Q5（不做创作 DSL）、Q7（所有权/隐私/验证） |
| **阶段三 · 意图入口/上层语义层**（按具体目标触发） | 仅对已批准的具体游戏/引擎/模拟器/工具目标接入结构化意图，做多模态计划与兜底的最小垂直切片 | C1 目标与本地接口决策/威胁模型/fallback 价值阶梯；C2 CueIngress、CueVocabulary/CueResolver、AudioFallback、统一时间线与 Trace/Replay | 确定具体目标与本地接口策略（#23）；#24 blocked by #23,#21,#22；阶段二 B2/B3 完成 | 仅目标接入；CueIngress 隔离/权限/限流/会话/时钟边界测试通过；CueResolver 多模态计划与降级/断连清理通过；AudioFallback provenance=inferred 与显式 cue 优先级/冲突测试通过；未核实字节拒绝；Trace/Replay 默认关闭/脱敏/有界；L2/L3 真机/听感 pending | [#23](https://github.com/hunposhuyang/ds5hub-linux/issues/23) → [#24](https://github.com/hunposhuyang/ds5hub-linux/issues/24)；#24 另需 #21、#22 | #23 C1、#24 C2；用户决策门：Q3（本地接口范围与具体游戏目标），以及 Q7 的接口安全/隐私约束 |
| **后续 P2-10 Stage B/C**（延后，另行评估） | 多设备能力模型、按设备 profile/校准隔离、设备选择器、多 Engine/锁、Bridge/EventServer 端口、AudioRouting primary | 按 ADR-0012 第 2.3 节文件级清单落地 Stage B/C；双假设备测试矩阵；双真实控制器（USB/BT 混合）验收 | 单设备阶段一稳定；接口已预留 `device_id`/`session_id`；用户 Q6 拍板；另立增量 ADR | Stage B/C 清单实现；双假设备测试通过；双真实控制器 L2 验收通过；单手柄 API/配置/CLI 兼容 | 主线阶段一/接口预留；另行 ADR 与用户决策 | P2-10（[#10](https://github.com/hunposhuyang/ds5hub-linux/issues/10)）；用户决策门：Q6（近期是否必须双控制器/故障隔离）；不预做 CellMesh/lease/进程隔离 |

## Issue 映射与依赖

| Issue | 名称 | 阶段 | Blocked by | 启动/退出要点 |
|---|---|---|---|---|
| [#14](https://github.com/hunposhuyang/ds5hub-linux/issues/14) | 架构主线总跟踪 | 全程 | 无 | 保持 open 直到三阶段全部完成或明确取消；不改变 v0.4.0 口径 |
| [#15](https://github.com/hunposhuyang/ds5hub-linux/issues/15) | A1 拆 Engine / 实时核心 seam / RenderPlan | 阶段一 | 无（建议在 #19 之后/并行） | 默认 golden 不变 + 热路径守卫 + 模块处置对齐 |
| [#16](https://github.com/hunposhuyang/ds5hub-linux/issues/16) | A2 主时钟联合与呈现映射 | 阶段一 | 无（与 #15 同阶段可并行） | 离线确定性 + measured/pending 不冒充真机 + 时钟原点兼容 |
| [#17](https://github.com/hunposhuyang/ds5hub-linux/issues/17) | A3 输出链单一最终限幅/provenance | 阶段一 | 无（与 #15 同阶段可并行） | 旧 golden + 唯一最终 limiter + 每块可追溯；听感待验 |
| [#18](https://github.com/hunposhuyang/ds5hub-linux/issues/18) | A4 DeviceModel/DeviceSession 与单源 | 阶段一 | 无（与 #15 同阶段可并行） | 扩散测试 + 0x20 单源 + 旧 16+34 兼容 |
| [#19](https://github.com/hunposhuyang/ds5hub-linux/issues/19) | A5 冻结旧路径契约/真实基线/模块处置表 | 阶段一 | 无（建议最先启动） | 外部契约 + 兼容矩阵 + 真实环境基线 + 白盒退役计划 |
| [#20](https://github.com/hunposhuyang/ds5hub-linux/issues/20) | B1 实时运行时 PoC 与决策门 | 阶段二 | #15、#19 | PoC 报告 + 用户运行时/权限/兼容决策；未批不生产实现 |
| [#21](https://github.com/hunposhuyang/ds5hub-linux/issues/21) | B2 类型化 Program IR 与编译/诊断边界 | 阶段二 | #20 | 仅现有能力；版本失效/诊断/lowering/静态上界；不做 DSL |
| [#22](https://github.com/hunposhuyang/ds5hub-linux/issues/22) | B3 现有能力迁移与旧路径退役 | 阶段二 | #21 | 五条垂直链 shadow/reference；退役条件达成即删旧实现 |
| [#23](https://github.com/hunposhuyang/ds5hub-linux/issues/23) | C1 游戏意图接入目标与本地接口决策门 | 阶段三 | 无（需用户 Q3） | 目标/接口策略/威胁模型/fallback 价值阶梯；未定不写实现 |
| [#24](https://github.com/hunposhuyang/ds5hub-linux/issues/24) | C2 CueIngress/CueResolver/AudioFallback 垂直切片 | 阶段三 | #23、#21、#22 | 仅已确认目标；多模态计划/兜底 provenance/安全测试；真机 pending |

### 依赖图

```mermaid
flowchart LR
    subgraph S1["阶段一 #15–#19（同阶段可并行）"]
        A1["#15 A1 RenderCore seam"]
        A2["#16 A2 时钟/呈现映射"]
        A3["#17 A3 单一最终限幅/provenance"]
        A4["#18 A4 DeviceModel/DeviceSession"]
        A5["#19 A5 旧契约/基线/模块处置"]
    end
    B1["#20 B1 运行时 PoC/决策门"]
    B2["#21 B2 Program IR/编译诊断"]
    B3["#22 B3 能力迁移/旧路径退役"]
    C1["#23 C1 目标/本地接口决策门"]
    C2["#24 C2 CueIngress/CueResolver/AudioFallback"]
    A1 --> B1
    A5 --> B1
    B1 --> B2
    B2 --> B3
    C1 --> C2
    B2 --> C2
    B3 --> C2
```

文本版：

```text
#15 A1 ─┐
        ├─→ #20 B1 ─→ #21 B2 ─→ #22 B3 ─┐
#19 A5 ─┘                               ├─→ #24 C2
#23 C1 ─────────────────────────────────┘
#16 A2 / #17 A3 / #18 A4 与 #15 同阶段，无互相 blocked-by，可并行
#14 总跟踪全程
```

### 实际实施顺序建议

- **#19 A5 先启动**：先冻结旧默认/外部契约/真实基线/模块处置表，为所有重构
  提供可对比参考和退出条件；可与 #15 的外部契约测试编写并行。
- **#15 A1 建立 seam**，随后 **#17 A3 与 #18 A4 并行**（输出链与设备单源
  相对独立）；**#16 A2** 可在 seam 接口/时钟输入槽稳定后接入，但其离线
  模型/接口设计和测试可在阶段一早期并行准备。
- **#20 B1** 必须等 #15 与 #19；#21 B2 等 #20 用户决策门通过；#22 B3 等
  #21。阶段二未获批准时不启动生产实现。
- **#23 C1** 可随时启动用户访谈/目标/接口决策（不依赖代码），但 **#24 C2**
  必须等 #23、#21、#22；未确定具体目标前不写 CueIngress/CueResolver。
- 阶段一内部实施不等于 release：每个 issue 单独 PR/回退；版本节奏按阶段
  退出条件与发布评审确定，不虚构日期。

## 模块处置表（初稿）

### 保留（深 module 种子）

| 模块/文件 | 保留职责 | 约定 |
|---|---|---|
| `BtStreamPipeline`（`ds5/btstream.py`） | BT `0x36`/`0x32` 流策略、模式/静音门控/回退/sequence | 作为深 module 保留；只通过 seam/时钟映射接入，不改协议字节与旧默认 |
| `AudioRouting`（`ds5/audio_routing.py`） | 默认输出发现/恢复/切换与虚拟麦克风 claim 所有权 | 保留；多设备 primary 延后，不在阶段一预做 |
| `ControlSink` / `ControlCoordinator`（`ds5/control_sink.py`） | 字段 claim/所有权/冲突快照/有界释放与适配器 | 保留；阶段三 CueResolver 复用；只释放自有 claim |
| `CalibrationWorkflow`（`ds5/calibration_workflow.py`） | 校准工作流/基线/历史交互边界 | 保留；按设备隔离属 P2-10 Stage B/C 后续 |
| `RuntimeStatus`（`ds5/runtime_status.py`） | 只读六视图投影与 `SCHEMA_VERSION=1` | 保留固定 schema；新 trace/遥测独立 schema，不扩旧视图 |
| `HapticCatalog`（`ds5/haptic_catalog.py`） | 事件/变体/默认强度/声像单源 | 保留；Program IR 映射引用它，不另建事件表 |
| `HapticAssetLibrary` / `WavAsset`（`ds5/haptic_assets.py`、`ds5/wav_asset.py`） | 素材库/缓存/文件安全边界 | 保留；limits 后续从 schema/DeviceModel 派生，默认值不变 |
| `IdentityStore`（`ds5/device_identity.py`） | 加盐身份键、固件快照来源/隐私边界 | 保留；0x20 解析合并为单源后仍由其承载快照/隐私语义 |
| `AudioBackend` adapters（`ds5/audio_backend.py` 的 Pulse/PipeWire/Alsa） | 输出/监听后端端口集合 | 保留；采集策略/默认 backend 不变，时钟映射外挂 |
| `SampleClock` / `Timeline`（`ds5/sample_clock.py`、`ds5/timeline.py`） | host 48k 样本时钟与 ADR-0016 到点样本语义 | 保留兼容语义；作为 ClockFederation 的 host 输入，不破坏旧时钟原点 |

### 待拆/替换（逐项退役条件与验收）

| 对象/现状 | 目标归属 | 退役/删除条件 | 验收与证据 |
|---|---|---|---|
| **Engine 聚合职责**（`ds5/engine.py` 6,213 行/249 函数/363 状态/属性赋值；设备/音频/Bridge/EventServer/素材/波形/cue/控制/校准/状态耦合） | `RenderCore` 单设备样本域 seam + Legacy adapter + 控制面编排 | #15 完成 seam 抽取，样本域职责不再由 Engine 直接拼装；Engine 仅保留编排/控制面；外部契约测试、旧 golden 与热路径守卫通过，无重复块装配路径 | #15/#19；L0 确定性 + L1 模拟；真实线程性能 L2 pending |
| **重复 0x20 解析**（`ds5/calibrate.py:176-198` 与 `ds5/device_identity.py:596-637`） | `DeviceModel`/固件解析单源（保留 `FirmwareSnapshot` 来源与 `usable_for_profile` 语义） | 所有调用方改用单一解析实现，旧重复实现删除；静态/合成来源仍不可用于 profile，损坏/短/坏数据降级 unknown | #18 A4；0x20 单源测试、身份/能力/校准/隐私回归（L0/L1） |
| **重复能力/配置/limits/延迟常量与固定虚拟 USB 型号**（`capabilities.py` 只读发布 vs Engine/audio/bridge 分支；`config.py`/`engine.py`/`cli.py` 默认边界；`actuator_profiles.py`/`capabilities.py`/延迟常量；`usbip/protocol.py:80`、`descriptors.py:23` 固定 `0x0CE6`） | `DeviceModel`/`DeviceSession` + schema 派生配置/limits/延迟单源；能力驱动行为；虚拟 USB 型号由设备模型/传输适配器决定 | 新型号/固件/能力/limits 变更扩散测试只需改 DeviceModel/固件解析/适配器；旧重复表/分支删除；旧 16+34 配置兼容；虚拟 USB/Edge 行为有记录与回归 | #18 A4；扩散测试、0x20 单源、旧 16+34 测试、虚拟 USB/Edge 回归（L0/L1）；真机 edge/固件 L2 pending |
| **输出链多级限幅组合**（DSP `tanh`、Mixer `tanh`、HapticBus knee、OutputStage `tanh(0.95)`、写前 `clip`） | 新输出图固定**唯一最终 limiter** + 每级处理/旁路/延迟/补偿 provenance；旧链作为 `LegacyProgram` 精确保真 | 新路径/新图在旧默认与代表性 opt-in golden 通过、跨开关组合传递函数可解释、NaN/Inf 安全有限化且不静默吞错后，删除新路径中的多级隐式限幅；旧 legacy 链在用户 Q2 兼容决策前不删除 | #17 A3；L0 golden + L1 trace；L3 听感/A-B pending |
| **generation/deferred cleanup 内部形状**（`_AudioGeneration`、`_deferred_mixer_cleanup`、`_pending_waveform_cleanup`、`_retired_audio_generations` 等） | `RenderCore` 的 plan epoch/生命周期所有权；会话退役/清理单一路径 | A1 seam 与 B3 垂直迁移完成后旧清理路径删除；无 stale block 写入、无 use-after-retire/泄漏、无重复 cleanup 分支；每会话 generation 语义有确定性测试 | #15/#22；L0/L1 竞态/泄漏/陈旧块测试；真机长跑 L2 pending |

### 明确不先替换/删除

- **继承 ADR 的默认行为/隐私/安全/fail-closed**：旧默认逐样本/逐字节、
  RuntimeStatus/Bridge 固定 schema、身份与固件 fail-closed、控制 claim/release、
  默认不抢写内核/游戏字段、未核实字节拒绝——阶段一/二/三均不删除或放宽。
- **旧默认 Python 路径冻结（LegacyProgram）**：在用户 Q2 决定兼容精确度、
  `shadow/reference` 与退役条件满足前不删除、不重写、不强迫切换原生。
- **深 module 种子**（见“保留”表）：不在主线早期重写；仅通过 seam/派生
  接入，保留其边界与测试资产。
- **不预做项**：阶段一不引入原生实现/wire/创作 DSL/多设备进程隔离；
  不做 Score DSL/编辑器；不做未核实扳机/灯效协议字节；不做 CellMesh/lease/
  每设备进程隔离。

## 兼容矩阵（初稿）

| 外部面/契约 | v0.4.0 基线 | 目标/策略 | 验证方式 | 待用户决策 |
|---|---|---|---|---|
| 旧默认路径 | 旧 16 个 `DEFAULTS`、默认 argv、旧 golden、默认 PCM 逐样本/逐字节一致 | 阶段一/二/三保持零差异；任意阶段可回退 LegacyProgram/Legacy adapter | 旧 golden + 外部契约测试 + 同命令 `tools/baseline_measure.py` 前后对比 | Q2：永久逐样本保留还是只保证外部行为一致 |
| 34 个 opt-in 配置 | 默认关闭/legacy，默认值不变；各能力有既有 golden/测试 | 默认值不变；opt-in 精确度/容差待用户确认；任何变化须附 golden/差异与回退 | 代表性 opt-in golden + 逐变更参考输出/容差说明 | Q2：是否全部逐样本冻结、旧 Python 是否最终可删 |
| Wire/事件协议 | 无新 wire；ADR-0016 仅可选 `due_sample`/`capabilities`，默认关闭、旧形状逐字兼容 | 保持；宿主机本地游戏 cue 接口仅在 C1 批准后另立版本化/可选接口 ADR；未批准不新增 | wire 形状/EventServer 契约测试 + C1 ADR/C2 测试 | Q3：本地接口范围与首个游戏目标 |
| 配置/argv | 16+34 配置键、schema、默认 argv/旧保存文件兼容 | 默认不变；新增键须有 ADR/用户决策，不静默加入或改变默认保存文件 | Config/CLI/argv 契约测试、旧配置/保存文件回归 | 视新键需要（Q2/Q3） |
| RuntimeStatus / Bridge schema | 六视图与 `SCHEMA_VERSION=1`；`Bridge.observe` 9 键、`debug_metrics` 17 键 | 固定不改；新 trace/遥测/能力观察使用独立 schema，投影不 I/O/不加锁/不阻塞音频线程 | `test_runtime_status.py`/Bridge 外部契约测试、新旧字段对比 | 无需额外决策 |
| 控制所有权/安全/隐私 | 默认 off；只释放自有 claim；原始 serial/MAC 不落盘/不进状态/日志；静态/合成固件不可用于 profile | 保持并扩展到新路径（RenderCore/Program/CueResolver 复用所有权与隐私边界） | 控制/安全/隐私/fail-closed 回归；trace 脱敏/有界测试 | Q7：默认不抢写/trace 默认关闭脱敏/先真机后原生 |
| 本地游戏接口（规划中） | 不存在 | C1 拍板前不实现；若批准，版本化/可选/独立信任边界/权限/限流/审计/会话隔离 | C1 威胁模型与 ADR、C2 权限/恶意输入/重放测试 | Q3（+ Q7 安全/隐私） |
| 白盒测试耦合 | 97 文件/84,622 行/2,382 项测试，大量 `._` 私有访问/`mock.patch` | 先建外部契约测试；与退役模块强耦合的白盒测试随模块迁移/删除；不以“旧测试全过”等同新架构验收 | 模块→契约测试映射、PR 审查、退役测试清单；新路径独立确定性/守卫测试 | 无 |

### 白盒测试退役计划

1. **先建外部契约（#19 优先）**：在公开 interface 上覆盖 Config/argv、默认
   PCM/字节、EventServer/wire 形状、RuntimeStatus/Bridge 视图、控制
   claim/release、校准/身份 fail-closed、素材/profile 安全边界。
2. **垂直迁移**：#15–#18 每拆一个内部实现，先把行为断言迁到外部契约或确定性
   参考输出；与旧内部状态直接耦合的断言不原样保留，按模块处置表标记退役。
3. **与旧实现同步删除**：旧模块达到退役条件删除时，其专属白盒测试一并删除
   或迁移；PR 中列出新增/迁移/删除的测试映射。
4. **验收边界**：新架构验收必须包含自己的 L0/L1 守卫（热路径无锁/I/O/阻塞/
   分配、golden、兼容矩阵）；L2/L3 真机与听感独立记录；不把“全量旧测试通过”
   当作新架构验收或真机达标。

## 证据等级与硬件验证协议

### 证据等级

| 等级 | 范围 | 方法与工具 | 可声称 | 不可声称 |
|---|---|---|---|---|
| **L0 离线确定性** | fake clock/link/audio、单测、golden、离线 baseline | `unittest`、`tools/baseline_measure.py`、`tools/ds5_benchmark.py` | 离线行为/确定性/回归/静态上界 | 真实线程/真机延迟/听感/功耗/热 |
| **L1 仿真/模拟硬件** | fake 设备、虚拟 USB、合成音频、故障注入、模拟延迟/抖动/断连/重开 | 模拟对象/状态机/压力与边界测试（多设备双假设备后续另立） | 模拟条件下的逻辑/边界/降级 | 真机 USB/BT 声学/链路/权限达标 |
| **L2 真机 USB/BT** | 真实 DualSense/Edge、USB/BT、真 PipeWire/ALSA、真实线程/权限 | 真机录制/回环/时间戳/长跑/功耗/热；环境/命令/复现记录 | 在记录环境与版本下的实测结论 | 跨环境普适保证或 L3 听感结论 |
| **L3 人工听感/A-B** | 人工听感、盲听/A-B、执行器频响/失真、游戏同步/共存 | 盲听/对照记录、测量扫频/失真、真实游戏共存与人工评审 | 在给定环境/样本/记录下的感知结论 | 用模型/离线数字替代人工评审 |

### 协议要求

- 每项结论标注证据等级；模型值 `measured=False`/`pending_hardware=True`
  必须保留标记，不得在状态/文档/PR 中改写为硬件达标。
- 改造前后使用**同一命令/环境**并记录提交/版本、原始日志/数据位置与复现
  步骤；跨环境数字不直接比较；离线/仿真结果不能替代真机/听感验收。
- `tools/baseline_measure.py --section all` 与相关分段是 L0 基线；
  `tools/ds5_benchmark.py --mode boundary|performance --strict` 属于离线边界/
  性能对照，均不是 L2/L3 证明。
- 真机/听感项在原路线图 checkbox 保持 `[ ]`，新文档验收项也保持 `[ ]`；
  未测项在 PR/issue/文档中明确 `hardware pending`，不勾选、不隐瞒失败。

### 真机项目清单（hardware pending）

| 项目 | 指标/关注点 | 验证方法/协议 | 当前状态 |
|---|---|---|---|
| 端到端延迟与稳定性 | USB/BT 端到端延迟 p50/p99、抖动、下溢/欠载、迟到/丢弃 | 真机回环/时间戳与长跑；USB 与 BT 分开记录；同一命令/环境对比改造前后；统计环境与样本量 | pending（L2） |
| 扬声器-触觉时差 | 扬声器 cue/系统音频与触觉输出的时间差、45k/Opus/3k 校准与长漂移 | 真机录制同步脉冲/双通道时间戳；USB/BT 分开；模型 `measured=False` 只作规划 | pending（L2） |
| 执行器频响/失真 | 左右音圈频响/THD/底噪/极性/串扰、补偿前后 A/B | 扫频/外部测量/合成或真实素材；profile 来源需可核验；不把合成/静态固件当证据 | pending（L2/L3） |
| 功耗/热 | 长跑功耗、温度、降频/下溢/省电门控恢复 | 真实 USB/BT 长跑，记录环境/时长/负载与门控状态 | pending（L2） |
| 游戏同步/盲听 | 游戏触觉/音频/扳机/灯效共存、延迟/同步主观感受、盲听 A/B | 具体游戏/模拟器场景（阶段三目标由 C1 确认）；盲听/A-B 记录与人工审查 | pending（L2/L3） |
| 真实线程/权限/GC | 真实 PipeWire/蓝牙阻塞、线程竞争、GC 停顿、调度权限/打包 | 桌面真实环境压力/采样，记录权限与平台；PoC（B1）或 A5 基线覆盖 | pending（L1/L2） |

## 开发与协作规则

### Issue 模板要求

每个子 issue 保持 `Part of #14`，并至少包含：

- 阶段/编号与目标；
- 现状证据（代码位置/基线输出，不写未验证数字）；
- 范围与明确非目标（是否触及默认路径/配置/wire/隐私/多设备/原生/DSL）；
- 可测量验收标准与证据等级（L0–L3），真机 pending 单独列；
- 依赖/Blocked by 与用户决策门（如 Q1–Q7）；
- 回退/兼容说明与文档/ADR/GLOSSARY 更新要求。

### PR 拆分与评审

- 一个 PR 聚焦一个 issue 或一个垂直切片；不混合无关重构；默认关闭/opt-in
  变更必须保持默认路径不变。
- 涉及旧默认/契约的改动附同命令前后基线/外部契约测试；热路径改动附自动化
  守卫；安全/隐私/控制释放改动附 fail-closed 测试。
- 变更需同步更新 ADR/PRD/路线图/GLOSSARY 中受影响条目；文档链接/checkbox/
  schema 语义保持一致；不修改 v0.4.0 原真机 checkbox 与验收口径。
- 不在 PR/文档/测试中写入真实密钥、凭据或原始设备标识；trace/replay 默认
  关闭/脱敏/有界。

### 每阶段回退

- **阶段一**：新 seam/单源/输出图落在 Legacy adapter 或独立模块之后，旧默认
  路径可独立回退；单个 issue 失败不阻塞其他 issue 的回退/关闭。
- **阶段二**：B1 未通过或用户不批准则不进入生产实现；获批后 Program 路径
  先 opt-in + shadow/reference，LegacyProgram 始终可回退；退役条件未满足
  不删除旧实现。
- **阶段三**：垂直切片默认关闭、可禁用；未获 C1 批准不新增本地接口；系统
  音频 AudioFallback 可关闭并回退到现有 DSP/事件/cue；关闭切片不影响旧
  默认与阶段一/二。
- **P2-10**：多设备 Stage B/C 另行 ADR/里程碑，不阻塞或破坏单手柄默认。

### 文档与决策更新

- 架构/兼容/时间/所有权/安全决策写 ADR；新领域术语加入
  `GLOSSARY.md`（沿用现有 `_Avoid_` 风格，规划中术语标注“规划中”）。
- 范围、阶段顺序、依赖或验收口径变化同步更新本路线图与 PRD；`issues`
  状态与依赖保持真实，不用文档替代 issue 完成。
- #14 保持 open 直到三阶段全部完成或明确取消；真机/听感 pending 持续可见。

## 风险与待决策

- **阶段一风险**：Engine 重构与白盒测试惯性；以 #19 外部契约/基线先行、
  小步 PR、Legacy adapter 回退控制；真实线程基线未测前不承诺性能。
- **阶段二风险**：运行时决策成本/实时权限/打包；B1 PoC 先行；未批准不
  进入生产；Legacy/Program 双栈以退役条件约束；静态上界不等同墙钟证明。
- **阶段三风险**：具体目标未知/本地接口攻击面/未核实协议字节；C1 决策门
  与威胁模型先行，默认关闭/拒绝未核实字节，系统音频仅 provenance 兜底。
- **多设备风险**：P2-10 Stage B/C 延后可能不满足双控制器用户；接口仅预留
  `device_id`/`session_id`，文档不得暗示已支持，未来另立 ADR/真机验收。
- **证据误读风险**：L0/L1 结果被当成 L2/L3；强制证据等级、环境/命令/复现
  与 checkbox 口径，真机 pending 保持可见。

用户决策门（详述见 [ADR-0019](adr/0019-architecture-mainline-realtime-core-program-intent.md)
与 [PRD 开放问题](prd/v0.5-architecture-mainline.md)）：

- **Q1** 实时运行时/权限 → 阶段二 #20 进入前；
- **Q2** 兼容精确度（旧默认永久精确/34 opt-in 容差/旧 Python 能否删除）→
  阶段一接口约束与阶段二 #21/#22 进入前；
- **Q3** 本地接口范围与具体游戏目标 → 阶段三 #23/#24 进入前；
- **Q4** 性能目标（10 ms 硬期限/量子、p50/p99/抖动/欠载/CPU/电量）→
  阶段二 #20 与阶段三验收目标；
- **Q5** 创作范围（不做 Score DSL/编辑器）→ 阶段二 #21；
- **Q6** 多设备近期是否需要双控制器/故障隔离 → P2-10 后续；
- **Q7** 所有权/隐私/验证（默认不抢写、trace 默认关闭脱敏、先真机后原生）→
  全程与 #20/#24。

## 参考链接

- [ADR-0019：v0.5+ 架构主线](adr/0019-architecture-mainline-realtime-core-program-intent.md)
- [PRD：v0.5+ 架构主线](prd/v0.5-architecture-mainline.md)
- [v0.4.0 Issue 清单](roadmap-issues.md)
- [ADR 索引](adr/README.md)；相关 ADR：
  [0002](adr/0002-latency-and-clock-contract.md)、
  [0003](adr/0003-output-arbitration.md)、
  [0006](adr/0006-runtime-status-projection.md)、
  [0012](adr/0012-v040-offline-acceptance-device-identity-capabilities.md)、
  [0013](adr/0013-output-ownership-control-sink-p2-09.md)、
  [0014](adr/0014-haptic-bus-waveform-assets-speaker-sync.md)、
  [0015](adr/0015-quality-bt-downsampler-latency-telemetry-config.md)、
  [0016](adr/0016-event-due-sample-capability-inbox-clock.md)、
  [0017](adr/0017-audio-capture-policy-pure-pipewire.md)、
  [0018](adr/0018-actuator-response-calibration.md)
- 术语：[GLOSSARY.md](../GLOSSARY.md)
- 基线与工具：`tools/baseline_measure.py`、`tools/ds5_benchmark.py`
- GitHub issues：[#14](https://github.com/hunposhuyang/ds5hub-linux/issues/14)
  （总跟踪）、[#15](https://github.com/hunposhuyang/ds5hub-linux/issues/15)、
  [#16](https://github.com/hunposhuyang/ds5hub-linux/issues/16)、
  [#17](https://github.com/hunposhuyang/ds5hub-linux/issues/17)、
  [#18](https://github.com/hunposhuyang/ds5hub-linux/issues/18)、
  [#19](https://github.com/hunposhuyang/ds5hub-linux/issues/19)、
  [#20](https://github.com/hunposhuyang/ds5hub-linux/issues/20)、
  [#21](https://github.com/hunposhuyang/ds5hub-linux/issues/21)、
  [#22](https://github.com/hunposhuyang/ds5hub-linux/issues/22)、
  [#23](https://github.com/hunposhuyang/ds5hub-linux/issues/23)、
  [#24](https://github.com/hunposhuyang/ds5hub-linux/issues/24)、
  [#10](https://github.com/hunposhuyang/ds5hub-linux/issues/10)（P2-10）
