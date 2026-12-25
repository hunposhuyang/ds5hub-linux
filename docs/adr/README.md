# 架构决策记录（ADR）

本目录保存 DS5Hub Linux 的架构决策记录，随代码一起进入 Git，避免关键设计只留在
聊天记录或本机被忽略的 `docs/` 草稿中（其他本地分析文档仍由 `.gitignore` 忽略）。

## 流程

1. 复制 `0000-template.md` 新建 `NNNN-kebab-case-title.md`。
2. 状态使用：`Proposed`（提议中）、`Accepted`（已采纳）、`Rejected`（已拒绝）、
   `Superseded by ADR-NNNN`（被取代）。
3. 涉及触觉热路径、传输协议、时间同步或硬件行为的决策，必须先有可测量的基线和
   明确验收标准再进入实现。
4. 决策变更时新建 ADR 并互相引用，不直接改写已采纳的历史结论（可补充勘误）。

## 索引

| ADR | 标题 | 状态 |
|---|---|---|
| [0001](0001-haptic-waveform-bus.md) | 触觉波形总线与素材播放 | Proposed |
| [0002](0002-latency-and-clock-contract.md) | 延迟预算与样本时钟契约 | Proposed |
| [0003](0003-output-arbitration.md) | 输出调度与来源仲裁 | Proposed |
| [0004](0004-bt-downsample-quantization.md) | 蓝牙触觉降采样与量化 | Proposed |
| [0005](0005-bt-stream-pipeline-boundary.md) | 蓝牙音频/触觉流边界与所有权 | Proposed |
| [0006](0006-runtime-status-projection.md) | 运行状态只读投影与观察接口 | Proposed |
| [0007](0007-audio-routing-ownership.md) | 默认输出所有权收敛与音频路由边界 | Proposed |
| [0008](0008-calibration-workflow-ownership.md) | 校准工作流所有权与基线边界 | Proposed |
| [0009](0009-usbip-backend-ports-uac-ownership.md) | USB/IP 设备后端端口显式化与 UAC 状态所有权 | Proposed |
| [0010](0010-haptic-catalog-single-source.md) | 触觉事件目录单源化与命令构建边界 | Proposed |
| [0011](0011-haptic-profile-hot-reconfigure.md) | 触觉 DSP 配置原地热重配置 | Proposed |
| [0012](0012-v040-offline-acceptance-device-identity-capabilities.md) | v0.4.0 离线验收契约、P2-10 范围裁决与设备身份/能力模型 | Proposed |
| [0013](0013-output-ownership-control-sink-p2-09.md) | 输出字段所有权、ControlSink 与 P2-09 规范门禁 | Proposed |
| [0014](0014-haptic-bus-waveform-assets-speaker-sync.md) | 触觉两层波形总线、素材播放与扬声器 cue 同步 | Proposed |
| [0015](0015-quality-bt-downsampler-latency-telemetry-config.md) | 蓝牙高质量降采样器、延迟遥测与配置边界 | Proposed |
| [0016](0016-event-due-sample-capability-inbox-clock.md) | 事件时间戳、能力协商、inbox 顺序与时钟原点 | Proposed |
| [0017](0017-audio-capture-policy-pure-pipewire.md) | 低延迟采集策略与纯 PipeWire 监听 | Proposed |
| [0018](0018-actuator-response-calibration.md) | 执行器响应校准模型与补偿位置 | Proposed |
| [0019](0019-architecture-mainline-realtime-core-program-intent.md) | v0.5+ 架构主线：实时核心、统一执行计划与结构化意图 | Proposed |

> 说明：0012–0019 保持 `Proposed`（沿用 0001–0011 惯例）；各 ADR 文末实现状态
> 记录离线范围与 hardware pending，原验收 checkbox 保持 `[ ]`。状态列
> 表示设计决策状态，不表示真机验收完成。0019 记录 v0.5+ 架构主线（实时基础层/
> 统一执行层/结构化意图三层与三阶段）、hardware pending 与 issues #14–#24；
> 它是规划决策，不表示阶段一/二/三已实现。

## 基线测量

`tools/baseline_measure.py` 提供离线、可复现的当前基线数据（DSP 性能、事件延迟、
蓝牙降采样频响/失真、确定性蓝牙流、缓冲延迟模型、确定性时间线调度）。其中
`stream` 段使用 fake clock/codec/writer 驱动 `BtStreamPipeline` 的 `FULL`/
`HAPTICS`/`IDLE` 场景，记录 0x36/0x32 报文摘要、模式转移、队列/codec 调用与计数，
并记录当前 `libopus` 的 `opus_version`；`info.wall_time_ms` 仅为信息字段，不参与
确定性对比。`timeline` 段使用 `SampleClock`/`Timeline` 运行确定性样本域场景（无
墙钟），记录尽快播放与 `due_sample` 调度的 offset、半开块边界、迟到钳制/统计、
零长度块、容量拒绝与 `clear`/会话 cutoff，所有字段均为样本域确定性输出。
`downsample-quality` 段记录质量降采样器频响与确定性摘要；`waveform` 段记录
素材播放器稳态/抢占/队列边界与确定性输出；`speaker` 段记录 45k/Opus 离线时基与
同步计划代表组合（`measured=False`，不宣称真机同步）；`worst_case` 段在 fake
输出/单线程下测完整 `Engine._process_block` 的默认关闭与全 opt-in 组合，并记录
环境、阈值、活跃计数与降级标记。脚本 `--help` 的 `--section` 列表为
`dsp`/`mixer`/`downsample`/`downsample-quality`/`stream`/`latency`/`timeline`/
`waveform`/`speaker`/`worst_case`，可用 `--section <name>` 单独运行；默认 `all`
包含全部段。ADR 与路线图 Issue 中引用的“现状数据”应注明来自该脚本的哪一次
输出，并在改造前后用同一命令对比。

```sh
./.venv/bin/python3 tools/baseline_measure.py --json build/baseline.json
./.venv/bin/python3 tools/baseline_measure.py --section stream
./.venv/bin/python3 tools/baseline_measure.py --section timeline
./.venv/bin/python3 tools/baseline_measure.py --section waveform
./.venv/bin/python3 tools/baseline_measure.py --section speaker
./.venv/bin/python3 tools/baseline_measure.py --section worst_case
```

## 关联路线图

10 项官方级地基对齐任务见 [../roadmap-issues.md](../roadmap-issues.md)。
v0.5+ 架构主线（ADR-0019）见
[../roadmap-v0.5-architecture.md](../roadmap-v0.5-architecture.md)、
[../prd/v0.5-architecture-mainline.md](../prd/v0.5-architecture-mainline.md)
与 GitHub issues #14–#24（[#14 总跟踪](https://github.com/hunposhuyang/ds5hub-linux/issues/14)）。
