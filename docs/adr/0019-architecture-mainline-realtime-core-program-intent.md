# ADR-0019: v0.5+ 架构主线：实时核心、统一执行计划与结构化意图

- 状态：Proposed
- 日期：2026-12-25
- 关联 ADR：[ADR-0002](0002-latency-and-clock-contract.md) 延迟预算与样本时钟契约、
  [ADR-0003](0003-output-arbitration.md) 输出调度与来源仲裁、
  [ADR-0006](0006-runtime-status-projection.md) 运行状态只读投影与观察接口、
  [ADR-0012](0012-v040-offline-acceptance-device-identity-capabilities.md) v0.4.0
  离线验收契约/设备身份与能力模型、[ADR-0013](0013-output-ownership-control-sink-p2-09.md)
  输出字段所有权/ControlSink/P2-09、[ADR-0014](0014-haptic-bus-waveform-assets-speaker-sync.md)
  触觉两层波形总线/素材播放/扬声器 cue 同步、[ADR-0015](0015-quality-bt-downsampler-latency-telemetry-config.md)
  蓝牙高质量降采样器/延迟遥测/配置边界、[ADR-0016](0016-event-due-sample-capability-inbox-clock.md)
  事件时间戳/能力协商/inbox 顺序/时钟原点、[ADR-0017](0017-audio-capture-policy-pure-pipewire.md)
  低延迟采集策略与纯 PipeWire 监听、[ADR-0018](0018-actuator-response-calibration.md)
  执行器响应校准模型与补偿位置
- 关联路线图/Issue：总跟踪
  [#14](https://github.com/hunposhuyang/ds5hub-linux/issues/14)；阶段一
  [#15](https://github.com/hunposhuyang/ds5hub-linux/issues/15) A1、
  [#16](https://github.com/hunposhuyang/ds5hub-linux/issues/16) A2、
  [#17](https://github.com/hunposhuyang/ds5hub-linux/issues/17) A3、
  [#18](https://github.com/hunposhuyang/ds5hub-linux/issues/18) A4、
  [#19](https://github.com/hunposhuyang/ds5hub-linux/issues/19) A5；阶段二
  [#20](https://github.com/hunposhuyang/ds5hub-linux/issues/20) B1、
  [#21](https://github.com/hunposhuyang/ds5hub-linux/issues/21) B2、
  [#22](https://github.com/hunposhuyang/ds5hub-linux/issues/22) B3；阶段三
  [#23](https://github.com/hunposhuyang/ds5hub-linux/issues/23) C1、
  [#24](https://github.com/hunposhuyang/ds5hub-linux/issues/24) C2
- 关联文档：[PRD](../prd/v0.5-architecture-mainline.md)、
  [v0.5+ 架构路线图](../roadmap-v0.5-architecture.md)、
  [v0.4.0 Issue 清单](../roadmap-issues.md)
- 决策者：项目维护者与评审（阶段一可先行；阶段二/三受用户决策门约束）

## 背景与问题

v0.4.0 已交付 offline foundation 与一组默认关闭的 opt-in 能力，旧默认路径保持
逐样本/逐字节兼容。但项目继续向“真实游戏意图、稳定低延迟与可验证体验”演进时，
当前结构把性能、时间、设备事实、输出调音和兼容性都堆在同一个聚合层里，后续改动
的扩散半径持续变大。本 ADR 把两份需求材料与架构讲义中的准则——以代码和测试为
唯一事实来源、单一 source of truth、深 module/窄接口、兼容与 fail-closed 优先、
证据分级而非口头承诺——收敛为一条可执行、可回退、可分阶段决策的架构主线。

本 ADR 只记录架构主线的方向、边界与验收门禁，**不声称阶段一/二/三已实现，也不
声称任何 issue 已完成**。当前代码状态仍是 v0.4.0；阶段一从 #15–#19 开始推进，
阶段二、三为有条件目标态。

## 现状基线

以下为 2026-12-25 仓库体检与 issue #15–#19 记录的证据；未测量的硬件结论均保持
`pending`，不作为达标依据。

### 1. Engine 聚合与热路径

- `ds5/engine.py` 约 **6,213 行、249 函数、363 状态/属性赋值**；最高频改动集中在
  这一个类上，Engine 同时拥有设备发现、音频线程、Bridge/虚拟 USB、EventServer/
  mixer、素材/波形、cue、控制任务、校准和状态发布。
- `_AudioGeneration` 快照、`_deferred_mixer_cleanup`/`_pending_waveform_cleanup`/
  `_retired_audio_generations` 等多套 generation/deferred cleanup 形状，以及
  audio/EventServer/BridgeBackend/MicBridge/ControlTaskScheduler 的并行生命周期
  （`ds5/engine.py:151-190`、`605-615`、`2952-2983`）使状态所有权和清理时序难以
  局部推理。
- `_process_block` 热路径存在：
  - **Config 锁**：块内读取配置经 `Config.get()`/`Config.lock`
    （`ds5/engine.py:5516`、`ds5/config.py:350-352`）；
  - **分配**：每块构造输出缓冲与裁剪数组（`ds5/engine.py:5724-5727` 的
    `np.zeros`/`np.clip`）；
  - **运行时 SciPy/随机数**：事件合成在渲染路径内导入并调用
    `scipy.signal.sosfilt`，并使用层内 RNG
    （`ds5/event_synth.py:1246-1272`）；
  - **阻塞 I/O 与等待面**：`PadLink` 以 `nonblocking=False` 打开 hidraw
    （`ds5/engine.py:325`），控制/音频/桥接线程之间存在条件变量等待、join 与
    阻塞写路径，尚未被样本域 seam 隔离；最坏情况性能测试目前只在单线程 fake
    输出下运行。
- 既有离线基线工具为 `tools/baseline_measure.py`（`dsp`/`mixer`/`downsample`/
  `downsample-quality`/`stream`/`latency`/`timeline`/`waveform`/`speaker`/
  `worst_case` 段）与 `tools/ds5_benchmark.py`；它们不覆盖真实线程竞争、
  PipeWire/蓝牙阻塞、GC、调度权限与真机链路。

### 2. 输出链多级限幅

当前有效传递函数随 opt-in 组合和活动状态变化，至少同时存在：

| 位置 | 现状 | 代码 |
|---|---|---|
| DSP | `tanh` 饱和与增益后 `clip` | `ds5/dsp.py:486-491` |
| HapticMixer | 对混音底床再做 `np.tanh` | `ds5/haptic_mixer.py:452-453` |
| HapticBus | 0.9 连续 knee limiter | `ds5/haptic_bus.py:39-56`、`447-468` |
| HapticOutputStage | `tanh(x / 0.95) * 0.95` | `ds5/haptic_output_stage.py:26-40` |
| 写入前 | `np.clip(..., -1, 1)` | `ds5/engine.py:5724-5727` |

没有“唯一最终 limiter”的契约，也没有每块处理阶段/旁路/延迟/补偿的 provenance；
调音和听感实验无法稳定解释某个开关组合下的实际传递函数。

### 3. 时间语义多套

- 事件调度使用 host 48 kHz `SampleClock`/`Timeline` 的到点样本语义
  （`ds5/sample_clock.py`、`ds5/timeline.py`，见 ADR-0002/ADR-0016）。
- BT 链路同时存在 45 kHz reservoir、48 kHz Opus 帧与 3 kHz 触觉块；包节拍为
  `480 / 45000 = 10.667 ms`（`ds5/btstream.py:35`、`ds5/btcodec.py:34-39`）。
  Engine 生产路径当前传 `opus_lookahead_ms=0.0, libopus_available=False` 并丢弃
  warnings（`ds5/engine.py:1144-1156`）。
- `SpeakerCueLane` 以绝对 48 kHz 样本为 `start_sample`，并带延迟环
  （`ds5/speaker_sync.py:406`、`596`、`1033`）；`WaveformPlayer` 忽略
  `start_sample` 使用本地 cursor（`ds5/waveform_player.py:5-16`、`376`）；
  `ControlTaskScheduler` 使用约 20 ms host tick（`ds5/control_tasks.py:9-11`、
  `ds5/engine.py:4080-4081`）。
- `speaker_timebase()` 明确 `measured=False`/`pending_hardware=True`
  （`ds5/speaker_sync.py:1163-1253`）；legacy 重采样群延迟未知，真实 USB/BT
  与系统音频同步仍未测量。没有 `ClockFederation`/`PresentationMap`，任何
  “绝对呈现样本”都只是局部假设。

### 4. 设备、能力、配置与 limits 的多套平行模型

- **0x20 固件解析两处**：`ds5/calibrate.py:176-198`（`parse_info`）与
  `ds5/device_identity.py:596-637`（`FirmwareSnapshot.from_raw`）各自解析。
- **能力模型当前仍是只读发布物**：`ds5/capabilities.py` 是纯标准库数据模型，
  `RuntimeStatus` 默认关闭、开启时条件发布（ADR-0012）；行为路径仍由 Engine/
  audio/bridge 各自分支判断，能力表没有成为行为权威。
- **型号/传输/limits/默认值重复**：型号与链路判断散落于
  `ds5/capabilities.py`、`ds5/engine.py:1692-1748`、`ds5/audio.py:223-270`、
  `ds5/bridge.py:1370-1426`、`ds5/actuator_profiles.py`；配置默认/边界重复于
  `ds5/config.py:9-140`、`ds5/engine.py:706-730`、`ds5/cli.py:46-85`；延迟
  常量在 `ds5/hidproto.py`、`ds5/latency_budget.py` 与 `speaker_sync`/Engine
  之间多处复制。
- **虚拟 USB 固定型号**：`ds5/usbip/protocol.py:80` 与
  `ds5/usbip/descriptors.py:23` 固定 `0x0CE6`，Edge/其他型号在虚拟链路上的
  能力表达不完整。
- 身份隐私与校准信任门禁已经存在（ADR-0012/ADR-0018）：原始 serial/MAC 不
  落盘，静态缓存/合成固件不可用于 profile，未知型号/链路显式降级 fail-closed。

### 5. 缺少游戏意图入口

主路径的触觉来源是系统音频采集/DSP、本地事件 API/Studio、素材与 cue；没有
面向具体游戏的结构化意图入口（`CueIngress`/`CueResolver`）。系统音频分析只能
推断“像什么声音”，无法区分游戏事实（材质、动作、接触、状态、期限、优先级），
也不具备显式 cue 与推断兜底的 provenance 区分。

### 6. 测试与深 module 资产

- 测试规模：**97 个测试文件、84,622 行、2,382 项测试**（v0.4.0 全量
  `unittest`：2382 tests OK，skipped=5）；大量用例直接访问 `._` 私有属性或
  `mock.patch` 内部实现，白盒测试反向约束重构，不能把“全量旧测试通过”直接
  当作新架构验收。
- 应保留并作为深 module 种子的既有资产：`BtStreamPipeline`、`AudioRouting`、
  `ControlSink`/`ControlCoordinator`、`CalibrationWorkflow`、`RuntimeStatus`、
  `HapticCatalog`、`HapticAssetLibrary`/`WavAsset`、`IdentityStore`、
  `AudioBackend` adapters（`PulseBackend`/`PipeWireBackend`/`AlsaBackend`）
  以及 `HapticBus`/`HapticOutputStage` 中已验证的安全/限幅边界（在 A3 收敛）。

## 候选方案

### 方案 A：方向一 · 地基/实时基础层（先做）

- 做法：拆开 `Engine` 的聚合职责；建立单设备实时核心 seam（`RenderCore` +
  不可变 `RenderPlan`，10 ms 样本域单所有者、预分配、热路径无 Config 锁/I/O/
  阻塞）；建立 `ClockFederation`/`PresentationMap`；把输出链收敛为单一最终
  limiter 与处理 provenance；拆分 `DeviceModel`/`DeviceSession` 并合并 0x20/
  能力/配置/limits 单源；冻结旧路径为 Legacy adapter，建立外部契约测试与
  真实环境基线。
- 优点：直接降低变化扩散半径；为阶段二/三提供可测 seam 和准确基线；不改变
  旧默认行为，风险可控；是任何后续统一执行或意图接入的前置条件。
- 代价/风险：重构面大、周期长；需要迁移白盒测试到外部契约；真实环境基线
  需要真机/设备权限，未测项仍需 pending。

### 方案 B：方向二 · 执行升级/统一执行层（有条件目标态）

- 做法：在 A1/A5 后以 B1 限时 PoC 比较 Python 软实时、原生扩展、独立实时
  helper（延迟/抖动/下溢/CPU/分配/GC/权限/打包/回退），由用户拍板运行时；
  B2 定义不可变、带来源映射的类型化 Program IR 与编译器/诊断边界，只把现有
  事件/素材/补偿/限幅/延迟/cue/控制发射编译为固定执行图；B3 按垂直链逐步
  迁移并 shadow/reference 对比，满足条件后退役旧实现。
- 优点：按设备/传输 lowering 与静态资源上界可诊断；执行语义集中，性能与
  下溢/迟到可观测；为阶段三多模态计划提供统一执行底座。
- 代价/风险：运行时决策涉及实时权限、打包与支持平台成本；编译器/缓存失效/
  参考解释器增加工程量；静态资源上界不是墙钟证明；若长期保留双栈会形成
  第三套分支；B1 若证明无需升级或用户不批准，本方向不应进入生产实现。

### 方案 C：方向三 · 意图入口/上层语义层（按具体目标触发）

- 做法：C1 先确定具体游戏/引擎/模拟器/工具目标与本地接口策略（权限、
  认证、限流、消息大小、会话来源、优先级、时钟同步、隐私与重放隔离）；
  C2 只对已批准目标做最小垂直切片：`CueIngress`（不可信输入隔离在控制面）
  → `CueResolver`（结构化 cue 纯函数解析为多模态计划，复用 Program IR 与
  `ControlCoordinator`/`ControlSink`）→ `AudioFallback`（系统音频分析带
  `provenance=inferred` 兜底），统一时间线与 Trace/Replay（虚拟时钟/fake
  link、默认关闭/脱敏/有界）。
- 优点：真正让游戏意图进入系统，能区分游戏事实与音频推断；多模态同步与
  失败降级有明确语义；复用既有所有权与 fail-closed 边界。
- 代价/风险：强依赖具体目标与接口决策；本地接口带来认证/限流/隐私/重放
  攻击面；未核实扳机/灯效字节不能实现；依赖 B2/B3 的执行底座。

### 被否决/收缩的方案

- **一次性原生核 + ScoreDSL + CellMesh + CueWeave 全合并**：把运行时替换、
  创作语言、多设备网格和游戏语义层绑成一次交付，范围与验证面过大，且在
  没有真实性能缺口/具体游戏目标前无法验收。**否决**；改为一条主线、三层
  能力、三个阶段，逐层设门禁。
- **Score 创作语言/场景编辑器**：当前需求只覆盖既有事件/素材/配置/cue 的
  执行统一；创作 DSL 会引入语法、迁移、版本化与编辑器产品面，尚无验证过的
  用户需求。**否决/不做**；运行时只保留强度、声像、层更新、RNG、系统音频
  分析等参数槽/反应式节点。
- **每设备进程隔离**：P2-10 Stage B/C 尚未开始，多设备同时运行与真机混合
  USB/BT 行为未知；提前做进程模型/租约/资源隔离会绑定未验证假设。
  **延后/收缩**；近期只在接口保留 `device_id`/`session_id`，不预做
  CellMesh/lease/进程隔离，后续另立增量 ADR。
- **无具体游戏的 CueIngress**：没有目标游戏/引擎/模拟器与本地接口策略时，
  cue 词汇、权限和消息边界都不可验证，容易变成猜测协议或通用事件总线。
  **否决**；系统音频仅作带 provenance 的兜底保留，阶段三按具体目标触发。

## 决策

### 1. 一条主线、三层能力、三个阶段

采用**一条架构主线**，不是三个互斥方向；按层建设、按阶段设退出条件：

1. **阶段一 · 地基/实时基础层（现在开始，#15–#19）**：拆 Engine/实时核心
   seam/RenderPlan；ClockFederation/PresentationMap；唯一最终 limiter 与
   provenance；DeviceModel/DeviceSession 与 0x20/能力/配置单源；冻结旧契约/
   真实基线/模块处置表。阶段一**不改变旧默认行为**，**不新增原生实现**，
   **不新增 wire/协议**，**不做创作 DSL**。
2. **阶段二 · 执行升级/统一执行层（有条件目标态，#20–#22）**：仅在阶段一
   完成、B1 PoC 证明存在真实性能/确定性缺口，且**用户拍板实时运行时**之后
   进入；只把现有能力编译为类型化 Program IR，**不做 Score DSL/编辑器**。
   旧默认 Python 路径冻结为 `LegacyProgram`；原生/新路径**不承诺 bit-exact**，
   以确定性参考输出 + 容差验收；静态资源上界只用于容量拒绝/诊断，**不是
   墙钟证明**。若 PoC 结论或用户决定不升级，阶段二不进入生产实现。
3. **阶段三 · 意图入口/上层语义层（按具体目标触发，#23–#24）**：仅在确定
   **具体游戏/引擎/模拟器/工具目标**并拍板**本地接口策略**之后，做最小垂直
   切片（`CueIngress`/`CueResolver`/`AudioFallback`）。系统音频只作带
   `provenance=inferred` 的兜底，不冒充游戏事实；未核实的扳机/灯效协议字节
   **不猜、不提供命名 API**；本地接口未获批准前不新增 wire。

### 2. 多设备边界

P2-10 Stage B/C（按设备 profile/校准隔离、设备选择器、多 Engine/每设备锁、
Bridge/EventServer 端口、AudioRouting primary、双假设备/双真机）继续延后，
不属于本主线近期承诺。阶段一/二只在接口保留 `device_id`/`session_id`，
**不预做 CellMesh/lease/进程隔离**；多设备落地时另立增量 ADR，并保持单手柄
默认路径兼容。

### 3. 不变量与边界

- **兼容冻结**：旧 16 个 `DEFAULTS` + 34 个 `OPT_IN_DEFAULTS` 配置、默认
  argv、旧 golden、默认 PCM 逐样本/逐字节行为、opt-in 默认值保持不变。
- **固定 schema**：`RuntimeStatus` 六视图与 `SCHEMA_VERSION=1`、`Bridge.observe`
  9 键、`debug_metrics` 17 键保持不变；新增观察使用独立条件视图/遥测 schema，
  不扩旧形状。
- **无新 wire**：不新增外部协议/字段；唯一已批准的可选字段仍是 ADR-0016 的
  向后兼容 `due_sample`/`capabilities`（默认关闭，旧形状逐字兼容）。宿主机
  本地游戏 cue 接口是否允许，必须由 C1 用户决策；未拍板前不新增。
- **安全/隐私/fail-closed**：原始 serial/MAC 不进入文件名、JSON、日志或
  RuntimeStatus；静态缓存/合成固件不用于 profile；未知型号/链路显式降级；
  不静默吞错或猜测未核实字节；默认不抢内核/游戏字段，释放仅针对本应用
  claim；trace/replay 默认关闭、脱敏、有界，重放使用虚拟时钟/fake link，
  不重复触发设备副作用。
- **证据分级**：所有性能/同步/听感结论按 L0 离线确定性 → L1 仿真/模拟硬件
  → L2 真机 USB/BT → L3 人工听感/A-B 分级；模型值（`measured=False`/
  `pending_hardware`）不得被状态或文档宣称为硬件达标。
- **非 issue-complete**：新文档验收项保持 `[ ]`，真机 pending 如实记录，
  不以离线通过代替真机/听感验收。

### 4. 拒绝的过度承诺

- 不承诺 **Python 硬实时**：GIL、GC、调度与页错误无法由语言层消除；B1 之前
  只按软实时评估，实时权限/原生扩展/独立进程由用户拍板。
- 不承诺“**静态资源上界 = 墙钟证明**”：上界只做容量拒绝/诊断，实际期限
  必须靠运行时 deadline miss/下溢/drop/steal 统计与真机测量证明。
- 不承诺“**epoch ring 消除生命周期复杂度**”：generation/deferred cleanup/
  会话退役仍需要明确所有权与清理纪律，只能简化不能免除。
- 不承诺**原生 bit-exact**：编译/降级/优化与浮点差异存在；新路径用确定性
  参考输出 + 容差，旧默认 Python 路径保持精确。
- 不承诺**没有 ClockFederation/PresentationMap 的绝对呈现样本**：跨 48k/
  45k/Opus/3k/系统音频/控制 tick 的期限必须有显式时基映射与 provenance。
- 不承诺**没有唯一最终 limiter 与 provenance 的输出链**可解释或可调音；
  多级 `tanh`/knee/clip 的组合不构成稳定契约。

### 5. 关键未决问题（需用户拍板）

1. **实时运行时/权限**：是否允许原生扩展/独立实时进程，接受实时调度权限
   与打包成本？否则是否接受 Python 软实时、不承诺硬实时？
2. **兼容精确度**：旧默认路径逐样本/逐字节永久保留，还是只保证未来外部
   行为一致？34 个 opt-in 是否全部逐样本冻结？旧 Python 实现能否最终删除？
3. **本地接口范围与具体游戏目标**：“无新 wire”是否包括宿主机本地游戏 cue
   接口？首个具体游戏/引擎/模拟器接入目标是什么？
4. **性能目标**：10 ms 是硬期限还是渲染量子？目标平台端到端 p50/p99、
   抖动、欠载率、CPU/电量目标？
5. **创作范围**：现阶段不做 Score DSL/编辑器，只编译现有事件/素材/配置/
   cue，是否同意？
6. **多设备**：近期是否必须双控制器并故障隔离？还是先单设备、接口预留？
7. **所有权/隐私/验证**：默认不抢内核/游戏字段、trace/replay 默认关闭脱敏、
   先真实硬件测量再决定原生方案，是否认可？

## 验收标准（可测量）

> 以下为新规划验收项，当前全部保持 `[ ]`；不代表 v0.4.0 已完成或真机已达标。

- [ ] **阶段一（#15–#19，L0/L1 为主）**：
  - [ ] #15：`RenderCore`/`RenderPlan` seam 落地，`Engine` 不再在热路径直接
    聚合全部职责；默认关闭路径与旧 golden/逐样本输出零差异；热路径守卫证明
    无 Config 锁、无 I/O、无阻塞等待、稳态零异常分配；公开行为与
    RuntimeStatus/Bridge 固定 schema 不变。
  - [ ] #16：ClockFederation/PresentationMap 离线确定性覆盖 USB/BT bridge/
    raw/系统音频/断连重开/漂移/迟到/下溢；`measured=False`/pending 不被
    宣称为硬件达标；旧时钟原点行为不变；输出可追溯映射与参数来源。
  - [ ] #17：输出图定义唯一最终 limiter；旧默认/代表性 opt-in golden 回归
    通过；每块可追溯处理阶段/limiter/旁路/延迟来源；NaN/Inf 安全有限化且
    不静默吞错。
  - [ ] #18：DeviceModel/DeviceSession 拆分；0x20 解析单源；能力驱动行为；
    配置/limits/延迟常量单源；设备/固件差异扩散测试通过；旧 16+34 配置兼容；
    虚拟 USB/Edge 有明确记录与回归。
  - [ ] #19：外部契约测试可在公开接口复现；旧默认逐样本/逐字节基线保存；
    模块处置表（保留/替换/删除/退役条件）与本文/PRD/路线图对齐；真实线程/
    音频栈基线记录环境/命令/结果，未知硬件项 pending；白盒测试退役计划
    文档化。
- [ ] **阶段二（#20–#22，仅用户批准后）**：
  - [ ] #20：PoC 报告含环境/命令/复现、延迟/抖动/下溢/CPU/分配/GC/权限/
    打包数据，模型值与实测分离；用户拍板运行时/兼容/权限并记录到 ADR/PRD；
    旧默认路径可回退且不强装不可用权限组件。
  - [ ] #21：Program IR/Manifest/Diagnostics/source map/版本与缓存失效键
    契约写入 ADR/PRD；仅现有能力的映射/旧 golden 对照/超容量诊断/运行期
    不读 JSON/文件/配置测试通过；不做创作 DSL，不猜未核实字节。
  - [ ] #22：每条垂直链（事件/层 → 素材/波形 → 补偿/限幅/延迟 → 扬声器
    cue → 控制发射/claim）有 shadow/reference 与旧 golden 对比；默认路径
    零回归；热路径守卫通过；退役条件达成后删除旧实现，不长期保留第三套
    分支；真机延迟/下溢/同步/听感独立记录。
- [ ] **阶段三（#23–#24，仅具体目标 + 本地接口拍板后）**：
  - [ ] #23：记录首个接入目标与本地接口策略（或明确暂缓并保留 fallback
    路线）；若允许新本地接口，形成版本化/可选/权限/限流/审计 ADR；明确无
    游戏接入时的用户可测价值与失败淘汰条件。
  - [ ] #24：仅接入已确认目标；端到端 cue p50/p99、抖动/迟到/丢弃/合并率
    可测；多模态对齐/降级/断连/会话关闭清理、权限/恶意输入测试通过；
    AudioFallback 与显式 cue 冲突/共存规则测试通过；未核实扳机/灯效仍无
    命名 API；真机听感/同步与人工审查独立记录。
- [ ] **全局不变量**：旧 16+34 配置、默认 argv/golden/PCM、RuntimeStatus 六
  视图/`SCHEMA_VERSION=1`、Bridge observe 9 键/debug_metrics 17 键保持；无
  除 ADR-0016 可选字段之外的新 wire；安全/隐私/fail-closed 测试通过。
- [ ] **真机与证据**：USB/BT 延迟/抖动/下溢、扬声器-触觉时差、执行器频响/
  失真、功耗/热、游戏同步/人工听感按 L2/L3 记录；当前均 **hardware pending**，
  不勾选真机项。

## 迁移与回退

- **阶段一（增量、默认不变）**：先按 #19 冻结外部契约与基线，再按 #15 建立
  seam、#17/#18/#16 并行推进；新逻辑落在独立模块或 Legacy adapter 之后，
  旧默认路径与既有 opt-in 默认值保持不变。每个 issue 单独可回退到旧路径；
  新旧对比使用同一 `tools/baseline_measure.py`/对照命令，提交附前后结果。
- **阶段二（决策门先行）**：B1 PoC 先于生产实现；未通过 PoC 或用户不批准
  原生/独立进程时，允许停留在阶段一的 Python 软实时/LegacyProgram，不强迫
  切换运行时。获批后 Program 路径先 opt-in + shadow/reference，LegacyProgram
  始终可回退；按垂直链迁移，只有 shadow/参考对比、热路径守卫与兼容矩阵满足
  后才删除旧实现，避免 Legacy/Program/第三套分支永久并存。
- **阶段三（独立切片可关闭）**：C1 未拍板不实现；获批后垂直切片默认关闭，
  只接已确认目标，本地接口（如批准）独立信任边界且可禁用；系统音频
  AudioFallback 可单独关闭并回退到现有 DSP/事件/cue 路径；关闭切片不影响
  旧默认与阶段一/二路径。
- **数据/协议兼容**：阶段一/二不新增配置键或 wire（除已批准 ADR-0016 可选
  字段）；不迁移/覆盖旧配置、身份、校准历史与素材；新数据路径保持既有权限/
  加盐身份/损坏隔离语义；失败时 fail-closed 或回退旧路径，不静默降级。

## 风险与未验证项

- **真实运行环境基线缺失**：现有最坏情况仅单线程 fake 输出，真实线程竞争、
  PipeWire/蓝牙阻塞、GC、调度权限和真机链路未测；由 #19 基线 + #20 PoC
  补足，未测前不承诺 p50/p99 或硬实时。
- **时钟与同步未验证**：BT 45k/Opus/3k、系统音频采集、legacy 重采样群延迟
  与真机 USB/BT 延迟/漂移未测；A2 只交付离线确定性与 measured/pending 模型，
  真机同步阈值与 45k/Opus 校准保持 hardware pending。
- **输出调音与听感风险**：收敛 limiter 可能改变主观听感/增益结构；以旧默认
  golden 冻结、逐级 provenance 与 L3 A/B 验证控制，不宣称听感已达标。
- **双栈永久化风险**：LegacyProgram 与新 Program/意图层可能长期并存；通过
  模块处置表的退役条件、shadow 对比与删除门禁控制，禁止无退出条件地保留
  第三套分支。
- **白盒测试惯性**：大量私有访问/`mock.patch` 会阻碍重构或造成“旧测试通过
  但新契约未验”的错觉；先建外部契约测试并执行白盒测试退役计划。
- **单源化行为漂移**：合并 0x20/能力/配置/limits 可能暴露隐藏差异；以旧
  16+34 配置/身份/校准/虚拟 USB 回归与扩散测试约束，未知保持 fail-closed。
- **阶段二范围蔓延**：Program IR 容易滑向创作 DSL；以明确非目标、运行时
  参数槽与用户 Q5 决策门约束。
- **阶段三接口与安全风险**：具体游戏目标未知，本地接口引入权限/认证/限流/
  恶意输入/重放隔离问题；C1 先做威胁模型与接口 ADR，未核实扳机/灯效字节
  继续拒绝。
- **多设备预期管理**：P2-10 Stage B/C 延后可能不满足双控制器用户；文档与
  状态不得暗示支持多设备同时运行，未来另立 ADR/真机里程碑。
- **无原生 bit-exact 的容差定义**：阶段二需按能力明确参考输出与容差范围；
  用户 Q2 未拍板前，不承诺可删除旧 Python 实现。

## 参考

- [PRD：v0.5+ 架构主线](../prd/v0.5-architecture-mainline.md)
- [v0.5+ 架构路线图](../roadmap-v0.5-architecture.md)
- [v0.4.0 Issue 清单](../roadmap-issues.md)
- 关联 ADR：
  [0002](0002-latency-and-clock-contract.md)、
  [0003](0003-output-arbitration.md)、
  [0006](0006-runtime-status-projection.md)、
  [0012](0012-v040-offline-acceptance-device-identity-capabilities.md)、
  [0013](0013-output-ownership-control-sink-p2-09.md)、
  [0014](0014-haptic-bus-waveform-assets-speaker-sync.md)、
  [0015](0015-quality-bt-downsampler-latency-telemetry-config.md)、
  [0016](0016-event-due-sample-capability-inbox-clock.md)、
  [0017](0017-audio-capture-policy-pure-pipewire.md)、
  [0018](0018-actuator-response-calibration.md)
- 代码位置：`ds5/engine.py`（`_process_block`、`_AudioGeneration`、
  `_deferred_mixer_cleanup`）、`ds5/config.py`、`ds5/event_synth.py`、
  `ds5/dsp.py`、`ds5/haptic_mixer.py`、`ds5/haptic_bus.py`、
  `ds5/haptic_output_stage.py`、`ds5/sample_clock.py`、`ds5/timeline.py`、
  `ds5/btstream.py`、`ds5/btcodec.py`、`ds5/speaker_sync.py`、
  `ds5/waveform_player.py`、`ds5/control_tasks.py`、`ds5/calibrate.py`、
  `ds5/device_identity.py`、`ds5/capabilities.py`、`ds5/audio.py`、
  `ds5/bridge.py`、`ds5/actuator_profiles.py`、`ds5/usbip/protocol.py`、
  `ds5/usbip/descriptors.py`
- 基线与工具：`tools/baseline_measure.py`、`tools/ds5_benchmark.py`、
  `docs/adr/README.md`
- GitHub issues：[#14](https://github.com/hunposhuyang/ds5hub-linux/issues/14)
  （总跟踪）、[#15](https://github.com/hunposhuyang/ds5hub-linux/issues/15)–[#24](https://github.com/hunposhuyang/ds5hub-linux/issues/24)
