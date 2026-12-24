# ADR-0001: 触觉波形总线与素材播放

- 状态：Proposed
- 日期：2026-12-23
- 关联路线图：P0-01 全带宽触觉波形直通、P1-05 触觉素材播放引擎
- 决策者：待评审

## 背景与问题

当前触觉输出只有两类生成器：

1. 音频 DSP（`ds5/dsp.py`）把系统音频分成 3 个频段，再映射到 65/115/165 Hz 三个
   固定载波，输出是载波包络合成，不是任意波形；
2. 事件合成（`ds5/event_synth.py`）用确定性模态 + 带限噪声配方合成瞬态/持续层，
   输出低通约 340 Hz。

而官方 PS5 游戏的触觉是**音频式波形/PCM**（USB 4 声道中的音圈通道；蓝牙以
3 kHz、8-bit 立体声 `0x32/0x36` 传输）：开发者制作/生成任意波形素材，由游戏事件
触发播放或混合。我们目前没有一条“任意 48 kHz PCM/素材波形 → 手柄”的通用通道，
也没有素材播放引擎（循环、淡入淡出、变体、优先级、语音池）。继续只在 DSP 里调参
无法触及官方级体验上限。

## 现状基线

- USB 描述符来自真实 DualSense：UAC1 4 声道 48 kHz 16-bit，声道 0/1 扬声器、
  2/3 左右触觉（`ds5/usbip/ds5_descriptors.json`）。
- 蓝牙流：`ds5/hidproto.py` 流报告 builder（`stream_report` /
  `haptics_only_report`），`0x36` 398 B / `0x32` 142 B，64 B = 32 帧双声道
  3 kHz 8-bit。
- 引擎输出：`ds5/engine.py` `_write_audio` 只写 4 声道的触觉两路；`ds5/dsp.py`
  输出 3 载波；`ds5/haptic_mixer.py` 只混合事件合成层。
- 基线数据由 `tools/baseline_measure.py` 的 `dsp`/`mixer`/`downsample` 段生成，需在
  实施前后各跑一次并保存 JSON。

## 候选方案

### 方案 A：统一的触觉波形总线 + 可插拔生成源

- 定义统一的触觉样本格式（内部建议 48 kHz、双声道、float32 或 S16），所有来源都产出
  同一格式的样本块：系统音频 DSP、事件合成层、波形素材播放器、未来原生游戏直通。
- USB 输出直接写 48 kHz 4 声道；蓝牙输出经独立高保真重采样/量化模块（ADR-0004）。
- 现有 `HapticEngine` 和 `EventSynth` 保持算法不变，作为总线上的两个 Source 接入；
  新增 `WaveformPlayer`（素材/波形流）作为第三个 Source。
- 通过特性开关先并行旧路径，验证后再切换默认。

### 方案 B：全音频图/节点式混音架构

- 引入通用音频图（节点、延迟补偿、多总线）驱动触觉、扬声器与麦克风。
- 优点：扩展性强；代价：改造面大、风险高，与当前单线程 10 ms 循环和桥接模型冲突。

### 方案 C：只扩展现有事件合成参数

- 继续给 `event_synth` 增加载波和参数，不引入任意波形通道。
- 优点：改动小；代价：无法承载官方式 48 kHz 素材，达不到上限，否决。

## 决策

采用**方案 A**：先建立纵向最小闭环——“一条 48 kHz 波形/素材 → USB 4 声道与
BT `0x32/0x36`”，默认行为不变、由开关启用；验证通过后再迁移现有 DSP/事件源到同一
总线，并扩展素材播放能力。

## 验收标准（可测量）

- [ ] 48 kHz 正弦扫频与至少 1 个真实素材可分别经 USB 与蓝牙输出，无爆音/丢帧。
- [ ] 蓝牙输出在 100 Hz–1 kHz 的频响偏差、失真/量化指标优于 ADR-0004 设定的门槛。
- [ ] 默认配置下现有 DSP/事件输出与 v0.3.0 保持逐样本/可解释一致。
- [ ] 新路径有特性开关，可一键回退旧实现；空闲静音门控与省电行为不回退。
- [ ] 新增离线 golden vector 测试与真机回归清单项。

## 不做范围

- 暂不制作游戏专属素材库或单游戏适配内容。
- 不改动蓝牙 HID 报文格式与 USB 描述符（沿用已捕获的真实描述符）。

## 迁移与回退

第一阶段新增独立波形通道与开关，不修改默认路径；第二阶段把现有 DSP/事件层适配为
Source；第三阶段切换默认并保留旧路径至少一个次版本。

## 风险与未验证项

- 控制器音圈的可用频带上限、左右一致性与失真需实机扫频测量。
- USB 直连与蓝牙桥接两条输出路径的真实延迟与频响需分别验证。
- 长时间播放素材的 CPU/内存/欠载行为需用基准与真机压力测试验证。

## 参考

- `ds5/engine.py`、`ds5/dsp.py`、`ds5/haptic_mixer.py`、`ds5/bridge.py`、`ds5/hidproto.py`
- `docs/adr/0002-latency-and-clock-contract.md`、`0004-bt-downsample-quantization.md`
- 采访：Astro's Playroom 触觉基于 waveforms（Digital Trends, 2020-11）

## 更新（0.3.9，见 ADR-0014）

- 原“把现有 DSP/事件与 WaveformPlayer 作为同一总线上的 Source 接入”的候选
  表述已有后续结论：v0.4.0 不重写 `HapticMixer`，`HapticBus` 放在
  `_apply_mixer()` 之后、`_write_audio()` 之前，采用**两层优先级
  `WaveformSource > legacy mixed bed`**（事件/DSP 相对优先级不变），默认
  `waveform_bus_enabled=False` 不构造/不调用。
- `WaveformSource.render_at` 返回契约、单次 limiter + raw residual 状态机、
  240 帧精确淡化、`PcmStreamSource` 有界 ring/partial de-click、异常/pause/
  reset 契约见 [ADR-0014](0014-haptic-bus-waveform-assets-speaker-sync.md)。
- P1-05 `WaveformPlayer` 实现 `WaveformSource` 并挂在 `HapticBus`；P1-06 补偿
  不放在 `HapticMixer`，而是经 `HapticOutputStage` 放在 bus 之后、最终
  limiter 之前；P1-08 `HapticDelayRing` 位于同一 stage 末尾（详见 ADR-0014/
  ADR-0018）。本 ADR 其余历史结论与验收项保持不变；真机项仍 pending。
