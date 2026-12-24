# ADR-0002: 延迟预算与样本时钟契约

- 状态：Proposed
- 日期：2026-12-23
- 关联路线图：P0-03 低延迟与缓冲工程、P0-04 统一输出调度器、P1-07 低延迟采集与接入
- 决策者：待评审

## 背景与问题

当前链路没有显式的延迟契约和共享样本时钟：

- `Engine` 音频循环 `HOP=480`（10 ms）；
- `PwOut`/`pacat` 默认 `--latency-msec=20`、`--process-time-msec=10`；
- 蓝牙 `hidproto.STREAM_DEFAULT_LATENCY = 0x20`（代码注释约 40 ms 控制器缓冲，
  `0x10` 约 28 ms 仍有下调空间）；
- `BridgeBackend` 队列 `ISO_OUT_QUEUE_MAX=4`、`MAX_PENDING_PACKETS=3`，BT 节拍
  `STREAM_PERIOD=10.67 ms`；
- 事件协议（`ds5/event_proto.py`）`Event`/`Layer` 无时间戳，TCP 到达后在下一个
  10 ms 块被处理；持续层租约 `LEASE_MS=1000` 为秒级；
- 系统音频触觉还需经 `parec` 约 20 ms 采集和 STFT（NFFT=1024）分析窗。

官方 PS5 在游戏引擎内使用统一音频/触觉样本时钟与音频端口调度（社区逆向显示原生振动
端口 48 kHz S16 双声道、256 帧颗粒约 5.3 ms；官方具体数值未公开）。我们的延迟与
时间抖动明显更重，且与声音/画面不同源同步。

## 现状基线

- 静态缓冲模型由 `tools/baseline_measure.py --section latency` 输出；
- 事件处理延迟/块延迟由 `--section mixer`、`--section dsp` 输出；
- 端到端延迟必须实机测量（USB 与 BT 分开），离线脚本会明确标注“模型/未实测”。

## 候选方案

### 方案 A：共享样本时钟 + 带时间戳的调度队列（推荐）

- 定义内部单调样本时钟（从引擎启动或音频输出流起点计数），所有触觉命令可携带
  `due_sample`（绝对样本位置）或相对延迟；未带时间戳的命令保持“尽快播放”兼容语义。
- `HapticMixer` 在样本级调度事件与层，支持在 `due_sample` 精确开始、循环、交叉淡化；
  10 ms 处理块只作为执行批次，不再把事件时间量化到块边界。
- 输出端定义延迟预算：USB（目标值由实机测量后填入）与 BT 分开；记录并补偿各段已知
  延迟（采集、DSP 分析窗、输出缓冲、控制器缓冲），通过配置/命令允许读取当前预算。
- 将 `STREAM_DEFAULT_LATENCY` 等缓冲深度参数纳入配置并实测稳定性（优先测试 `0x10`）。

### 方案 B：仅降低缓冲，不改事件时间语义

- 保留“到达即播”，只把缓冲和队列缩小。
- 优点：改动小；代价：延迟抖动、与音画同步、游戏事件精确触发仍无解，否决作为终态。

### 方案 C：在游戏/引擎侧直接取时间线（最准但依赖接入）

- 通过 PipeWire 元数据/音频插件/游戏事件接口获取应用音频时间线，与触觉调度对齐。
- 作为 P1-07 的增强方向，与方案 A 兼容，不作为唯一方案。

## 决策

采用**方案 A**，分阶段落实：
1. 先测量并公开当前基线（延迟模型 + 实机方法）；
2. 接口层加入样本时钟与时间戳字段（协议向后兼容，旧字段/旧客户端仍可用）；
3. 实现调度队列与延迟补偿；再逐步缩小缓冲和改善采集路径；
4. 每个阶段都以测量数据验收，不凭感觉调小 buffer。

## 实现状态（0.3.2，部分）

候选 2 已在 0.3.2 落地**内部**共享样本时钟与显式时间线，仅覆盖宿主 Event 的
样本级调度；协议与蓝牙时间域未改动，ADR 状态保持 Proposed。

- **样本时钟**：`ds5/sample_clock.py` 提供 48 kHz 单调样本位置，`Engine` 每次
  启动新建实例，每块单点推进，覆盖启用/禁用/校准保持/无 mixer/异常路径；仅用
  标准库，不读取墙钟，不依赖 numpy/scipy。
- **时间线**：`ds5/timeline.py` 保存待执行命令与显式 `due_sample`，支持尽快播放
  哨兵、半开块区间解析、迟到钳制到块首并统计 `late`/`late_samples`、有界容量
  拒绝、`clear`/会话截止与零长度块规则；无内部锁，由 `HapticMixer` 的 `_lock`
  串行访问。
- **合成器与混合器**：`HapticSynth` 增加 `seek`/`render_at` 与 `handle_event`/
  `handle_layer` 的 `at_sample` 入口，`_sample_pos` 作为唯一游标，默认
  `process(n)` 行为保持；`HapticMixer` 支持注入共享或私有 clock、`schedule()` 仅
  允许 Event 携带显式 `due_sample`（Layer/Control 拒绝）、每块最多 2 个 Event，
  inbox 命令不占时间线容量，并处理 clear/SessionClosed 截止。
- **引擎与音频**：`_audio_io_lock` 原子保护音频 token/generation 与 `_out`，
  `_audio_process_lock` 串行 `_process_block`，`_audio_loop` 显式捕获
  token/clock/mixer，旧线程不会写入新输出；状态输出新增只读 `sample_pos`/
  `stale_blocks` 与时间线计数。
- **基线**：`tools/baseline_measure.py --section timeline` 增加确定性时间线段
  （无墙钟），覆盖 ASAP/到期调度、offset、迟到、容量与 cutoff；
  `measure_latency_model` 改为引用生产常量；`ds5/audio.py` 集中
  `AUDIO_LATENCY_MS=20`、`AUDIO_PROCESS_TIME_MS=10`。
- **偏差与未做项**：仅内部 Event 实现样本级调度，Layer/Control、duck/hold 仍为
  块级；协议 wire 的 `due_sample`/welcome 未实现（旧字段保持兼容）；蓝牙流仍保持
  墙钟与 45 kHz 时基，跨时基映射未做；P0-03 的端到端延迟测量/补偿与 P0-04 的
  输出仲裁尚未实现。已知取舍：音频重开窗口最多一个块的事件可能随旧块输出一起被
  丢弃（计入 `stale_blocks`），事件不会被消费两次。
- **验证**：`tests/test_sample_clock.py`、`tests/test_timeline.py`、
  `tests/test_timeline_golden.py` 及事件/合成器/混合器/引擎相关测试通过；完整测试
  1212 项通过、4 项跳过。原“验收标准”各项未勾选，待协议、跨时基与实机测量完成后
  再评审。

## 验收标准（可测量）

- [ ] 文档定义并实测 USB/BT 端到端延迟 p50/p95，达到评审确定的目标值。
- [ ] 带时间戳事件在目标样本位置触发，误差 ≤ 1 个样本（或声明的最小调度粒度）。
- [ ] 空闲静音门控/0x32 省电行为不回退；恢复播放首帧无丢失/爆音。
- [ ] 系统音频触觉延迟 ≤ 评审目标；`baseline_measure.py` 前后对比可见。
- [ ] 新增时间戳调度、延迟补偿与跨时钟漂移的离线/仿真测试。

## 不做范围

- 不改变 DualSense 蓝牙报文时序与 HID 协议；不做网络时钟同步。
- 不承诺官方未公开的具体延迟数字；目标值以本机实测与用户测试为准。

## 迁移与回退

协议新增可选字段不影响旧客户端；调度器可回退到“最近块立即播放”。配置中保留
旧缓冲默认值直到新路径通过实机稳定性验证。

## 风险与未验证项

- `0x10` 等更小控制器缓冲在弱蓝牙链路/不同适配器下的稳定性未知，需真机长测。
- Linux PipeWire/Pulse 采集与输出的实际延迟随设备/配置变化，需要测量工具与容差。
- 系统音频回采无法完全达到引擎内生成的低延迟，需要明确“音频驱动触觉”的可达上限。

## 参考

- `ds5/engine.py`、`ds5/audio.py`、`ds5/bridge.py`、`ds5/hidproto.py`、`ds5/event_proto.py`、`ds5/haptic_mixer.py`
- `tools/baseline_measure.py`
- 社区逆向：PS5 原生振动端口 48 kHz S16 双声道 256 帧颗粒（Prospero 相关公开研究）

## 更新（0.3.9，见 ADR-0015、ADR-0016）

- **wire `due_sample`/能力协商/时钟原点**：0.4.0 在 `Event` 末尾新增
  `due_sample=None`、wire 校验顺序置于 `seq` 之后、`due_sample:null` 接受为
  None；hello/welcome 可选 capabilities 与 old-server 回退、scheduler 关闭
  拒绝 due 不消耗 token、`HapticMixer` 四阶段块顺序与时钟原点四路径（启动新
  时钟/音频重开保持位置丢 pending/设备重连保持原点/stop-start 新原点）见
  [ADR-0016](0016-event-due-sample-capability-inbox-clock.md)。
- **延迟目标裁决（P0-03）**：本轮只交付 host 侧测量能力（独立
  `LatencyTelemetry` + `RuntimeStatus.telemetry()` +
  `TELEMETRY_SCHEMA_VERSION=1`）、静态预算模型 `ds5/latency_budget.py` 与
  `tools/latency_probe.py`（`--generate`/`--analyze` 离线分析）以及队列/延迟
  字节配置（`bt_max_pending_packets`/`bt_iso_out_queue_max`/
  `bt_stream_latency_byte∈{16,32,64}`）；**不宣称 USB/BT p50/p95 目标达标**，
  真机端到端 p50/p95、`0x10` 弱链路与 BT 45k/≥10 min 漂移测量保持 pending。
- **延迟遥测不扩旧接口**：不扩 `debug_metrics()` 17 键、`Bridge.observe()` 9 键、
  RuntimeStatus 六视图/`SCHEMA_VERSION=1`；`iso_out_queue` 保持 `deque[bytes]`
  形状，并行 `_iso_out_meta` 存 age/byte_len；字段/单位/钩子与 `block_process_ms`
  等口径见 [ADR-0015](0015-quality-bt-downsampler-latency-telemetry-config.md)。
- 本 ADR 原“达到评审确定的目标值”在 0.4.0 口径下修订为“交付测量能力与静态
  预算，不以未实测数值宣称达标”；原验收 checkbox 保持 `[ ]`；队列配置默认值
  `bt_max_pending_packets=3`、`bt_iso_out_queue_max=4` 与旧常量保持一致。
- **实现状态（0.3.10）**：host 遥测（`ds5/latency_telemetry.py` +
  `RuntimeStatus.telemetry()`）、静态预算（`ds5/latency_budget.py`）与
  `tools/latency_probe.py` 已交付并完成配置/引擎/桥接接线；真机 USB/BT 端到端
  p50/p95 目标仍 pending，不宣称数值达标。
- **注记（0.3.12，P1-07）**：纯 PipeWire 采集策略/目标解析已离线落地
  （见 [ADR-0017](0017-audio-capture-policy-pure-pipewire.md)），但真实
  PipeWire 采集 target/4 声道与端到端延迟仍未实测，延迟目标保持 pending。
