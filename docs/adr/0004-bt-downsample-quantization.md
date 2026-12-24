# ADR-0004: 蓝牙触觉降采样与量化

- 状态：Proposed
- 日期：2026-12-23
- 关联路线图：P0-02 高品质蓝牙降采样链、P0-01 全带宽触觉波形直通
- 决策者：待评审

## 背景与问题

蓝牙 DualSense 的触觉负载固定为 64 B = 32 帧双声道 3 kHz 8-bit signed（每
10.67 ms 一包，`0x32/0x36`）。当前 `ds5/btcodec.py` `HapticDownsampler` 的做法：

1. `_LinearResampler` 48 kHz → 45 kHz（线性插值，无抗混叠滤波器）；
2. 每 480 帧 @45 kHz 按 15:1 求平均（矩形窗低通）得到 32 帧 @3 kHz；
3. 对 S16 求和 `/3840` 截断（trunc）后 clamp 到 S8，无 dither/噪声整形。

问题：线性插值 + 矩形平均的阻带抑制有限，高频/瞬态容易混叠；截断引入直流偏置与
谐波失真，低电平细节（±数 LSB）会被直接抹掉。USB 路径不经过此降采样，直接 48 kHz；
若未来支持任意波形素材，蓝牙路径的失真/噪声会成为 P0 体验上限瓶颈。

## 现状基线

`tools/baseline_measure.py --section downsample` 输出当前实现的：

- 各频率（50 Hz–2 kHz）相对 100 Hz 的幅频响应；
- 100 Hz 测试音的谐波失真（THD）与底噪/直流偏置；
- 3 kHz 输出帧数与丢帧/延迟模型。

## 候选方案

### 方案 A：高质量多相 FIR 重采样 + dither/噪声整形（推荐）

- 48 kHz → 3 kHz 直接（或保留 45 kHz reservoir 中间帧以兼容现有 480 帧节拍），使用
  设计好的低通抗混叠 FIR（多相/半带实现，保证实时性能）。
- 定点/浮点转换使用舍入代替截断；S8 量化前加入可选 TPDF dither 与一阶/二阶误差
  反馈噪声整形（需实测对 8-bit 音圈信号的主观/客观收益，避免过度高频噪声）。
- 保持每包 64 B、10.67 ms 节拍、左右声道独立与现有下发接口不变。

### 方案 B：提高蓝牙哈夫曼/压缩效率

- 把触觉波形压缩/换协议减少码率。受手柄固件协议限制，不现实，否决。

### 方案 C：保持现状，只靠内容侧调参

- 会持续受 8-bit 量化与混叠上限限制，且与官方地基不一致，否决。

## 决策

采用**方案 A**，先用基线脚本量化现状，再以离线测试（频率响应、THD、量化噪声、
golden vectors）验证新降采样器；实现时保留旧实现作特性开关对照，实机 A/B 后再切换
默认。开关和默认值需确保不改变静音门控/0x32 省电逻辑；静音门控阈值与流模式由
`BtStreamPipeline` 的策略层持有，不随 downsampler 实现变化（见 ADR-0005）。

## 验收标准（可测量）

- [ ] 48k→3k 通带（100 Hz–1 kHz）幅频偏差 ≤ 评审阈值（建议 ≤ 1.5 dB），
      1.4 kHz 以上有明显衰减，混叠抑制优于旧实现。
- [ ] 100 Hz 测试音 THD/底噪优于旧实现（基线脚本记录前后数值）。
- [ ] 每包仍为 64 B、32 帧双声道，4096 帧/秒节拍与现有 0x32/0x36 对齐。
- [ ] 无新增长时 CPU 热点；离线基准与真机测试无丢包/卡顿。
- [ ] 新增频响、失真、量化/golden vector 单元测试。

## 不做范围

- 不修改蓝牙 HID 报文布局、CRC、包频或手柄固件。
- USB 48 kHz 路径不做此降采样（由 ADR-0001 直接输出）。

## 迁移与回退

先作为独立模块与测试实现；`BtStreamPipeline` 已提供 `downsampler` 构造注入点，后续
通过配置开关在其中选择新旧 downsampler（见 ADR-0005），默认短暂保持旧实现，实机
验证通过后切换默认并保留开关回退；旧 golden 输出保留用于对比。

## 风险与未验证项

- 控制器固件是否对 3 kHz S8 再做内部滤波/插值未知；需实机测量确认可闻/可感收益。
- 噪声整形在 8-bit 下的听感/手感收益和潜在高频啸叫需用户 A/B 主观验证。
- 现有 45 kHz reservoir 帧节拍与新的直接 48k→3k 方案需要确认不会改变 speaker/触觉
  时序或丢帧统计。

## 参考

- `ds5/btcodec.py` `HapticDownsampler`、`ds5/btstream.py` `BtStreamPipeline`、
  `ds5/hidproto.py` `stream_report`/`haptics_only_report`
- `tools/baseline_measure.py`
- `docs/adr/0005-bt-stream-pipeline-boundary.md`
- 社区协议资料：DualSense BT `0x32`/`0x36` 触觉 3 kHz 8-bit 立体声 32 帧

## 更新（0.3.9，见 ADR-0015）

- 方案 A 的最终规格已冻结于
  [ADR-0015](0015-quality-bt-downsampler-latency-telemetry-config.md)：
  - **直接 48k→3k 16:1**（不保留 45k reservoir）；512 输入帧→32 输出帧/64 B，
    包数 `floor(N/512)` 与旧 `floor(N*15/16/480)` 相等，48 帧块首包仍在第 11
    块（528 帧）；`feed` 返回 `list[bytes]`，chunk 48/100/480/512 相位连续；
  - FIR 512 taps（16 phases×32 taps）、Kaiser β=5.65、线性相位；通带
    0–1000 Hz 纹波 ≤0.1 dB（相对 100 Hz ≤1.5 dB）、过渡 1000–1400 Hz、阻带
    ≥1400 Hz ≥60 dB；群延迟 255.5 样本 = 5.323 ms；Q1.23 int32 系数常量表由
    `tools/gen_haptic_fir.py` 生成/校验，int64 累加；`acc/2^(23+8)`、
    round-half-away-from-zero、clamp `[-128,127]`；
  - `dither`/`noise_shaping` **默认关闭**（`'none'`）；TPDF 为两个均匀
    `[-0.5,+0.5]` LSB 之和（总峰峰 ±1 LSB），seed 默认 `0x5D5EED`（0 视作
    未指定）；一阶误差反馈系数 1.0；reset/flush 清状态与 PRNG；
  - **门控解耦**：codec 不提供 `input_active/output_all_zero`；门控阈值由
    `BtStreamPipeline` 策略构造参数 `bt_haptic_silence_level` 持有（默认 255，
    保留旧类属性）；quality 初始也 255，不凭无实测改阈值；
  - `close()` 幂等、closed 后 feed/flush 抛 `RuntimeError`/reset no-op，由
    `BtStreamPipeline.close` 通过 `getattr(codec,'close')` 调用（所有权同
    `SpeakerReservoir`）；
  - 默认保持 **`legacy`** 旧 `HapticDownsampler`（旧字节/golden/测试不变）；
    quality 为 opt-in，启动构造时选择、不热切换；基线与真机 A/B 后切默认仍
    pending。
- 本 ADR 其余历史结论与验收项保持不变；真机 A/B 与主观收益验证 pending。

## 实现状态（0.3.10）

- P0-02 的 opt-in `QualityHapticDownsampler` 已实现：`ds5/bt_haptic_fir.py`
  （512 taps、16 phases×32、Kaiser β=5.65、cutoff 1200 Hz、线性相位、Q1.23
  int32 系数常量表、int64 累加、round-half-away-from-zero、群延迟 255.5 样本
  =5.323 ms）与 `ds5/btcodec.py` 的 `QualityHapticDownsampler`（直接 48k→3k
  16:1、512 输入帧→32 帧/64 B；TPDF dither 左右声道独立 PRNG、一阶误差反馈
  噪声整形，默认关闭，零输入仅在 `none/none` 下严格全零；`flush`/`reset`/
  `close` 语义）。默认仍为旧 `legacy` `HapticDownsampler`，旧字节/golden/默认
  argv 不变。
- 工具与测试：`tools/gen_haptic_fir.py` 生成/校验常量表（`--check` 通过，校验和
  `22f301df...`）；`tools/baseline_measure.py --section downsample-quality` 新增
  独立质量基线；`tests/test_bt_haptics_quality.py`、`tests/test_wave1_integration.py`
  （36 项）等覆盖；全量 unittest **1669 tests OK（skipped=4）**。
- 离线实测指标（0.35 s baseline 口径，`tools/baseline_measure.py --section
  downsample-quality`；0.5 s 测试口径另有数值，不混用）：通带纹波 0.014122 dB
  （相对 100 Hz 0.009488 dB），≥1400 Hz 阻带衰减 60.377379 dB；100 Hz 测试音
  THD quality -43.035 dB vs legacy -42.359 dB（改善约 0.676 dB）；dither RNG
  左右相关系数约 0.0294（独立状态）；480 帧 `feed` CPU p95≈0.06 ms。
- **未达成项（如实记录）**：残余噪声指标 `residual_rms` quality 0.2255 LSB vs
  legacy 0.1285 LSB，低电平 512/1024 同样更差——当前固定规格下原验收“底噪优于
  旧实现”**未达成，待评估**，不宣称 noise/底噪达标，原验收 checkbox 保持
  `[ ]`。
- 真机 A/B（扫频/真实音效、听感/无丢帧/省电门控）及是否将默认切到 `quality`
  仍 pending；本 ADR 历史内容与状态保持 Proposed。
