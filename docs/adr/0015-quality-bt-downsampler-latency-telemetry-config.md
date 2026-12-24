# ADR-0015: 蓝牙高质量降采样器、延迟遥测与配置边界

- 状态：Proposed
- 日期：2026-12-24
- 关联 ADR：ADR-0002 延迟预算与样本时钟契约、ADR-0004 蓝牙触觉降采样与量化、
  ADR-0005 蓝牙音频/触觉流边界与所有权、ADR-0006 运行状态只读投影与观察接口、
  ADR-0014 触觉两层波形总线/素材播放/扬声器 cue 同步、
  ADR-0017 低延迟采集策略与纯 PipeWire 监听
- 关联路线图：P0-02 高品质蓝牙降采样链、P0-03 低延迟与缓冲工程、
  P0-04 统一输出调度器（延迟契约部分）
- 决策者：评审通过（critic APPROVE，v10）

## 背景与问题

- 蓝牙触觉当前 `HapticDownsampler` 为 48k→45k 线性插值 + 15:1 矩形平均 +
  `/3840` 截断 S8，无抗混叠 FIR、无 dither/噪声整形；直接实现 quality 变体
  需要冻结精确的滤波器设计、量化/舍入、流式状态、flush/reset/close 与性能
  预算，且默认必须保持 `legacy`，不能改变旧 golden/字节/静音门控。
- 延迟目标（P0-03）目前只有静态缓冲模型，没有 host 遥测、没有延迟测量工具与
  配置边界；在无真机条件下不能宣称 p50/p95 目标达标，只能交付 host 侧测量
  能力、静态预算模型、离线分析工具和队列/延迟字节配置透传。
- 现有 `debug_metrics()` 17 键、`Bridge.observe()` 9 键、RuntimeStatus 六视图/
  `SCHEMA_VERSION=1` 已冻结；新遥测必须独立，不能扩展旧接口。
- 现有配置 `DEFAULTS` 16 键与默认 argv 是兼容契约；新增大量 opt-in 键若直接
  混入 `DEFAULTS` 会破坏 `Config().data == DEFAULTS`、默认保存结果与旧测试，
  且旧键保留的 raw 写入/NaN 保存拒绝契约不能改变。

本 ADR 冻结 QualityHapticDownsampler 规格、LatencyTelemetry/预算/探针、
配置双轨 `OPT_IN_DEFAULTS`/`CONFIG_SCHEMA` 与全部新增键及默认 argv 兼容规则；
不声称代码已实现。

## 现状基线

- `ds5/btcodec.py`：`HapticDownsampler`（48k→45k `_LinearResampler` → 15:1
  求和 `/3840` 截断 clamp S8）；`SpeakerReservoir` 已有 `close`/所有权模式。
- `ds5/btstream.py`：`BtStreamPipeline.HAPTIC_SILENCE_LEVEL = 255` 类属性、
  `MAX_PENDING_PACKETS = 3`；静音门控按输入原始峰值
  `hap_peak > int(self.HAPTIC_SILENCE_LEVEL)` 判定；流模式 FULL/HAPTICS/IDLE
  与 10.667 ms 包节拍。
- `ds5/hidproto.py`：`STREAM_DEFAULT_LATENCY = 0x20`；`stream_report`/
  `haptics_only_report` 接受 `latency` 参数。
- `ds5/bridge.py`：`ISO_OUT_QUEUE_MAX=4` 类常量；`iso_out_queue` 为
  `deque[bytes]`（形状/外部直接操作需保持）；`BridgeBackend` 无并行 meta、
  无线程安全遥测。
- `ds5/config.py`：`DEFAULTS` 16 键；`Config().data = deepcopy(DEFAULTS)`；
  `set/update` 对旧键保存 raw（NaN 在 save 时触发 `ValueError`）；
  `load` 只清洗已知旧键并忽略未知键；`reset` 恢复 DEFAULTS。
- `ds5/audio.py`：`AUDIO_LATENCY_MS=20`、`AUDIO_PROCESS_TIME_MS=10`；PwOut
  `pacat`/`pw-cat` argv、MonitorTap parec/pwcat argv、MicBridge 构造参数固定。
- `ds5/runtime_status.py`：六视图、`SCHEMA_VERSION=1`；无 telemetry 视图。
- `tools/baseline_measure.py`：已有 `downsample` 段（旧实现频响/THD/帧率）、
  `latency` 静态模型；没有 quality golden/段、没有延迟探针工具。
- 现有测试：`test_config.py`、`test_behavior_boundaries.py`、
  `test_btcodec.py`、`test_bt_stream_golden.py`、`test_latency_scenarios.py`、
  `test_performance_boundaries.py`、`test_bridge.py`、`test_runtime_status.py`
  等锁定旧默认行为。

## 决策

### 1. QualityHapticDownsampler（P0-02，opt-in）

- 默认仍使用旧 `HapticDownsampler`；新增 opt-in `QualityHapticDownsampler`
  （计划位于 `ds5/btcodec.py` 或新 FIR 模块），构造签名：
  `QualityHapticDownsampler(input_rate=48000, output_rate=3000, dither='none',
  noise_shaping='none', dither_seed=0x5D5EED)`；**只接受 48000→3000**。
- 节拍与输出：
  - 直接 48k→3000 **16:1**，不保留 45k reservoir；
  - 512 输入帧 → 32 输出帧/64 B；包数 `floor(N/512)` 与旧
    `floor(N*15/16/480)` 相等；
  - 48 帧块首个 packet 仍在第 11 块（528 帧），与旧 latency 测试一致；
  - `feed` 返回 `list[bytes]` 与旧一致，chunk 48/100/480/512 相位连续。
- FIR 原型与定点：
  - 512 taps（16 phases × 32 taps），Kaiser β=5.65，线性相位；
  - 通带 0–1000 Hz 纹波 ≤0.1 dB（相对 100 Hz ≤1.5 dB）；过渡
    1000–1400 Hz；阻带 ≥1400 Hz ≥60 dB；
  - 群延迟 255.5 输入样本 = **5.323 ms**（写入延迟预算/P1-08 对齐）；
  - Q1.23 定点 int32 系数硬编码常量表，由 `tools/gen_haptic_fir.py` 生成/
    校验（常量表 + 校验和/设计指标测试一并提交）；
  - int64 累加确保确定性；直接换算 S8：`acc / 2^(23+8)`，
    round-half-away-from-zero，clamp `[-128, 127]`；32 帧 × 2 声道交错 →
    64 B。
- dither / 噪声整形默认全关：
  - 零输入严格全零（dither/NS 都 off 时）；
  - `dither='tpdf'`：每声道确定性 xorshift32（默认 seed `0x5D5EED`），
    TPDF 为两个独立均匀 `[-0.5, +0.5]` LSB 之和（**总峰峰 ±1 LSB**，
    峰峰 2 LSB），加在 S8 量化前；`dither_seed=0` 视为未指定 → 默认
    `0x5D5EED`；有效 seed 1..2^32-1；xorshift32 状态非零；
  - `noise_shaping='first_order'`：每声道一阶误差反馈（误差 = 量化前 - 量化后，
    反馈下一样本，系数 1.0）；
  - `reset()`/`flush()` 清状态（flush 后同样重置 PRNG）；dither 开启时零输入
    **不保证**全零（文档明确，不与门控绑定）。
- 流式/生命周期：
  - 输入 ring 保存未满 512 的余量；FIR 历史跨 chunk 保持相位；
  - `flush()` partial zero-pad 到 512 输出最后一个 64 B 后清状态（无 partial
    返回 `[]`，与旧一致）；
  - `reset()` 清 ring/FIR/dither/NS，幂等；
  - `close()` 幂等，标记 closed 并释放缓冲；closed 后 `feed`/`flush` 抛
    `RuntimeError`，`reset` no-op；由 `BtStreamPipeline.close` 通过既有
    `getattr(codec, 'close')` 调用，所有权同 `SpeakerReservoir`。
- 性能：480 帧 `feed` p95 ≤0.5 ms、p99 ≤1 ms、硬上限 ≤2 ms；48 帧 p95
  ≤0.15 ms；纳入 performance boundaries/baseline。
- 门控解耦（遵守 ADR-0005）：
  - 不提供 `codec.input_active/output_all_zero`；`BtStreamPipeline` 仍只按
    输入原始峰值判活；
  - `HAPTIC_SILENCE_LEVEL` 改为 pipeline 策略构造参数
    `bt_haptic_silence_level`（默认 255 锁定旧默认）；保留
    `BtStreamPipeline.HAPTIC_SILENCE_LEVEL = 255` 类属性与构造参数
    `haptic_silence_level` 默认 255 供旧测试兼容；
  - quality 初始阈值也 255，不凭无实测改阈值；quality 不赋予 255“输出全零
    保证”，策略测试单独。
- 基线与选择：
  - 旧 baseline `downsample` 字段/值不变；新增独立 `downsample_quality` 段
    （频响/THD/低电平/FIR/群延迟/CPU）与独立 golden（chirp/正弦/低电平/零输入/
    partial flush，64 B SHA256，chunk 48/100/480/512 包数相等，频响/THD/混叠
    优于旧值，reset/flush/close/dither/NS 语义）；
  - 选择在 Bridge/Engine 启动构造时注入（配置键
    `bt_haptics_downsampler='legacy'|'quality'`，默认 legacy，非法→legacy），
    不在流中热切换；真机 A/B 后切默认 pending。

### 2. LatencyTelemetry 与静态预算（P0-03，opt-in）

- 不扩展 `debug_metrics()` 17 键、`Bridge.observe()` 9 键、RuntimeStatus 六视图/
  `SCHEMA_VERSION=1`。新增独立 `ds5/latency_telemetry.py`（仅标准库）与
  `RuntimeStatus.telemetry()` + `TELEMETRY_SCHEMA_VERSION=1`（独立于
  `SCHEMA_VERSION=1`）；`RuntimeSources` 增加可选 telemetry provider。
- 默认关闭（`latency_telemetry_enabled=False`）：`record_*` 全部 early-return，
  无计时调用、无分配、无新线程；开启后预算每 10 ms 块 p95 ≤0.2 ms、
  ring ≤64 KiB；测试宽松上限 p95 ≤0.5 ms。
- schema 1 字段（单位固定为 ms / samples / ppm）：
  `blocks`、`sample_pos`、`block_deadline_late`（count/max_ms）、
  `block_process_ms`（last/p50/p95）、`mixer_process_ms`、`write_ms`、
  `cue_drain_ms`、`due_events_late`（count）、`due_latency_samples`
  （last/p50/p95）、`monitor_underrun_blocks`、`monitor_short_samples`、
  `iso_queue_len`、`iso_queue_age_ms`（p50/p95/max）、
  `iso_queue_age_available`、`bt_pending_max`、`bt_stream_mode`、
  `host_sample_clock_ppm_60s`、`stale_blocks`、`dropped_events`、
  `inbox_due_rejected`。固定 ring（如 600 样本）预分配，无每块 list/dict
  分配；时间使用 `time.monotonic_ns`。
- 字段口径：
  - `block_process_ms`：完整 `Engine._process_block` 入口到返回（DSP→mixer→
    HapticBus→HapticOutputStage→`_write_audio`，含锁等待/cue drain/render，
    不含 `_audio_loop` sleep/tap read）；
  - `mixer_process_ms`：`HapticMixer.process` 调用 wall time；
  - `write_ms`：`_write_audio` 调用 wall time（含 `_audio_io_lock` 等待与
    out.write）；`cue_drain_ms` 为其中块首 cue 命令 drain 段（不重复相加）；
  - `block_deadline_late_ms`：音频线程计划 deadline 与实际开始处理之差
    （>0 计 count/max）；
  - `due_latency_samples`：实际应用 offset − effective_due（late samples），
    仅 due 事件；
  - `iso_queue_age_ms`：pop 时 `now - enqueued_monotonic`；ring 600 样本；
    `p50/p95` 样本数 <600 用已有样本，0 样本返回 `None`；snapshot 键始终存在；
  - `host_sample_clock_ppm_60s`：60 s 窗口内
    `(sample_pos 增量/48000 − monotonic 增量) / monotonic 增量 * 1e6`；
    音频重开/暂停/Engine start 重置窗口；暂停期间无块不累计；
  - `monitor_underrun_blocks`/`monitor_short_samples`：仅 Engine 调用
    `MonitorTap.read` 且注入 telemetry 时由 `MonitorTap.set_telemetry(telemetry)`
    计数；其他调用方不计。
- 钩子位置：Engine `_audio_loop`（deadline late、block process、tap short/
  underrun）、`_process_block`/`_write_audio`（mixer/write/cue timing）、
  `MonitorTap.read`（short/empty 计数，不改变补零行为；关闭时
  `set_telemetry(None)` 无计时/分配）、`BridgeBackend.submit_iso_out`/
  `_iso_out_loop`（仅 enabled 时维护并行 `_iso_out_meta`）；`Bridge.observe`/
  debug 不扩键；`RuntimeStatus.telemetry()` 读取 snapshot。
- `iso_out_queue` 保持 `deque[bytes]` 形状；并行 `_iso_out_meta` 存
  enqueued_monotonic/byte_len，与 data 同锁同增删；外部直接 append/pop 导致
  长度不一致时快照返回 `age_available=False`，不抛异常。
- 漂移：仅 host `SampleClock` vs monotonic 60 s 窗口 ppm；BT 45k/真机 ≥10 min
  漂移 pending。
- 延迟目标裁决：本轮**只交付测量能力 + 静态预算模型**
  `ds5/latency_budget.py`，不宣称 p50/p95 目标达标；区分：
  - host 样本粒度（1/48000 s、10 ms 块、due_sample 1 样本）；
  - USB 物理（UAC 1 ms/缓冲）；
  - BT 物理（10.667 ms 包 / controller buffer byte 近似 / Opus lookahead）；
  - 预算输出组件表含 `measured=False` / `pending_hardware`，包括 quality
    downsampler 群延迟 5.323 ms、legacy 重采样器延迟、P1-06 profile delay
    0..1024 样本@48k（0..21.333 ms）、speaker delay ring 0..200 ms 等；
    `measured=False` 不作为“达标”声明。
- 测量工具 `tools/latency_probe.py`（离线可测，硬件录制 pending）：
  - `--generate` 生成合成标记 WAV（48k stereo，脉冲/短 burst，无版权素材）
    与 marker 元数据 JSON：
    `{"schema":1,"rate":48000,"channels":2,"markers":[{"id":0,"sample":...}],
    "duration_s":...}`；
  - `--analyze recorded.wav markers.json` 从录制 WAV 检测标记到达样本，计算
    相对标记的延迟 p50/p95/max，输出 JSON；校验 WAV 48k/stereo/finite/未削波，
    错误码 `invalid_wav`/`sample_rate_mismatch`/`channel_mismatch`/
    `markers_invalid`/`marker_missing`/`clipped`/`empty_recording`；合成延迟
    WAV 单测；
  - 真实 USB/BT 回环录制 **hardware pending**；文档写明测量步骤（USB/BT
    分开、空闲恢复）。
- 队列/延迟字节配置（补充）：
  - `bt_max_pending_packets` 默认 3（1..8）、`bt_iso_out_queue_max` 默认 4
    （1..16），由 `BtStreamPipeline`/`BridgeBackend` 构造注入，旧常量默认保持
    一致；测试配置生效/默认不变；
  - `bt_stream_latency_byte` 允许值 **`16/32/64`**（默认 32；对应 wire 字节
    `0x10/0x20/0x40`），从 Config→BridgeBackend→BtStreamPipeline→
    `stream_report`/`haptics_only_report`（含 `0x32` fallback）透传；测试
    `0x10/0x20/0x40` 与默认 `0x20` 的报文字节。

### 3. 配置双轨 `OPT_IN_DEFAULTS` / `CONFIG_SCHEMA`

- 旧 `DEFAULTS` **16 键逐字不变**，`Config().data == DEFAULTS` 保持；新增独立
  `OPT_IN_DEFAULTS`/`CONFIG_SCHEMA`，默认/未配置时新键不进入 `Config.data`
  （显式保存/加载后按既有 `data` 机制存取；旧配置文件加载后仍保持 16 键）。
- `Config` 行为：
  - `get` 查找顺序 `data → DEFAULTS → OPT_IN_DEFAULTS → caller default`；
  - `load` 读取并 sanitize 两套键，未知键忽略；
  - `reset` 恢复旧 `DEFAULTS`、清除 opt-in 覆盖；
  - `save` 只写 `data`（默认保存结果与 v0.3.8 相同）；
  - 旧 16 键 `set/update` 保持 raw 不清洗（保留 NaN/Inf 在 `save` 抛
    `ValueError` 的契约）；新 schema 键在 `set` 前经 `CONFIG_SCHEMA` sanitize；
    `update()` 逐键处理，旧键 raw、新键 sanitize、未知键按旧行为 raw，
    失败回滚沿用现有原子语义；
  - 新增 `Config.sanitize(key, value)`。
- 新增键及默认/范围（全部在 `OPT_IN_DEFAULTS`/`CONFIG_SCHEMA`，默认均等于旧
  行为）：

  | 键 | 默认 | 取值/范围 |
  |---|---|---|
  | `waveform_bus_enabled` | `False` | bool |
  | `haptic_waveform_enabled` | `False` | bool |
  | `bt_haptics_downsampler` | `'legacy'` | `'legacy'\|'quality'`（非法→legacy） |
  | `bt_haptics_dither` | `'none'` | `'none'\|'tpdf'` |
  | `bt_haptics_noise_shaping` | `'none'` | `'none'\|'first_order'` |
  | `bt_haptic_silence_level` | `255` | int `[0, 32767]` |
  | `bt_stream_latency_byte` | `32` | `{16,32,64}`（非法→32） |
  | `event_scheduler_enabled` | `False` | bool |
  | `control_arbiter_mode` | `'off'` | `'off'\|'observe'\|'enforce'` |
  | `latency_telemetry_enabled` | `False` | bool |
  | `audio_output_latency_ms` | `20` | int `[2,1000]` |
  | `audio_capture_backend` | `'legacy'` | `'legacy'\|'auto'\|'pulse'\|'pipewire'` |
  | `audio_capture_latency_ms` | `20` | int `[2,1000]` |
  | `audio_capture_process_time_ms` | `10` | int `[1,100]` |
  | `audio_capture_sink` | `''` | 安全节点名（非空、≤256 字符、拒绝前导 `-`；空=未指定） |
  | `speaker_cue_enabled` | `False` | bool |
  | `speaker_sync_enabled` | `False` | bool |
  | `speaker_sync_target` | `'auto'` | `'auto'\|'speaker'\|'haptic'` |
  | `speaker_cue_delay_ms` | `0` | int `[0,200]` |
  | `haptic_assets_dir` | `''` | 绝对路径/`~/`/`~`，≤4096 字符（空=disabled） |
  | `haptic_asset_max_file_bytes` | `16777216`（16 MiB） | int `[65536, 134217728]`（64 KiB–128 MiB） |
  | `haptic_asset_max_duration_s` | `30.0` | float `[0.05, 120.0]`（秒） |
  | `haptic_asset_cache_bytes` | `33554432`（32 MiB） | int `[1048576, 268435456]`（1–256 MiB） |
  | `haptic_asset_max_files` | `256` | int `[1, 4096]` |
  | `haptic_waveform_max_voices` | `8` | int `[1,8]`（硬上限 8） |
  | `haptic_waveform_seed` | `0` | int `[0, 4294967295]` |
  | `haptic_compensation_enabled` | `False` | bool |
  | `haptic_compensation_profile` | `'auto'` | `'auto'\|'none'` |
  | `haptic_compensation_max_boost_db` | `6.0` | float `[0.0,12.0]` |
  | `haptic_compensation_headroom_db` | `3.0` | float `[0.0,12.0]` |
  | `haptic_compensation_allow_firmware_mismatch` | `False` | bool |
  | `bt_max_pending_packets` | `3` | int `[1,8]` |
  | `bt_iso_out_queue_max` | `4` | int `[1,16]` |
  | `device_capabilities_enabled` | `False` | bool |

- 其中素材/manifest 相关键为 `haptic_assets_dir`、`haptic_asset_max_file_bytes`、
  `haptic_asset_max_duration_s`、`haptic_asset_cache_bytes`、
  `haptic_asset_max_files`（与 ADR-0014 一致）；`control_arbiter_mode` 替代
  早期草案的 `control_arbiter_enabled`。
- 默认 argv 逐字保持：
  - PwOut：`--latency=20ms` / `--latency-msec=20 --process-time-msec=10`
    （Pulse process 仍按 `10 if latency==20 else max(1, latency//2)` 派生并
    校验 1..latency）；
  - MonitorTap：parec 20/10、pwcat `--latency=20ms`；
  - MicBridge：parec 20/10、pwcat 默认无 `--latency`（仅非 20 时在 `--target`
    前插入）；
  - `AudioTuning` 值对象（output/capture latency/process/sink）由 Engine 从
    Config 构造并传入 backend/MonitorTap/MicBridge；外部构造参数显式传入时
    优先，旧测试签名兼容；
  - `audio_capture_process_time_ms` 的 Pulse 路径 clamp ≤ latency；pw-cat
    忽略；`audio_output_latency_ms` 2..1000 默认 20。
- 测试：`tests/test_config_opt_in.py` 覆盖 schema 键集合一致、set/update/load/
  reset/save、边界/NaN/Inf/枚举/未知键/更新回滚、旧 `DEFAULTS` 16 键与旧 set
  raw 契约、旧配置迁移；配合旧默认 argv 逐字回归；新配置默认不改变
  `Config().data` 与保存结果。

## 验收标准（分层）

### 离线验收（0.4.0 目标）

- [ ] QualityHapticDownsampler：只接受 48k→3k；512 帧→32 帧/64 B；包数与旧
  `floor(N*15/16/480)` 相等；48 帧块首包仍在第 11 块；chunk 48/100/480/512
  相位连续；`feed` 返回类型一致。
- [ ] FIR/定点：512 taps（16×32）、Kaiser β=5.65、线性相位；通带/过渡/阻带
  指标测试；群延迟 255.5 样本=5.323 ms；Q1.23 常量表与 `tools/gen_haptic_fir.py`
  校验和；int64 累加、`acc/2^(23+8)`、round-half-away-from-zero、clamp；
  S8 交错 64 B。
- [ ] dither/NS：默认全关零输入严格全零；tpdf 确定性 xorshift32、seed 0→
  `0x5D5EED`、有效 seed 1..2^32-1、状态非零、TPDF 总峰峰 ±1 LSB；first_order
  误差反馈系数 1.0；reset/flush 清状态与 PRNG；dither 开启零输入不保证全零
  文档/测试。
- [ ] 流式/生命周期：partial ring、FIR 历史跨 chunk、flush partial zero-pad/
  无 partial `[]`、reset 幂等、close 幂等与 closed 后 feed/flush/reset 语义、
  `BtStreamPipeline.close` 经 `getattr` 调用；CPU p95/p99/硬上限；
  `HAPTIC_SILENCE_LEVEL` 类属性与 `bt_haptic_silence_level` 构造参数、门控
  独立策略测试；旧 baseline `downsample` 字段/值不变；新增
  `downsample_quality`/golden；默认 legacy、非法→legacy、启动构造注入不热切换。
- [ ] LatencyTelemetry：关闭零记录/零分配/无新线程；开启字段/单位/ring/预算；
  `RuntimeStatus.telemetry()`/`TELEMETRY_SCHEMA_VERSION=1` 独立于
  `SCHEMA_VERSION=1`；17/9/六视图不扩；`iso_out_queue` 形状不变、并行 meta
  同锁增删、外部直接 append/pop 时 `age_available=False` 不抛异常；
  `MonitorTap.set_telemetry(None)` 无计时/分配；60 s ppm 窗口重置/暂停语义；
  hooks 不改变旧输出。
- [ ] 静态预算 `latency_budget.py` 组件表含 `measured=False`/
  `pending_hardware`，不宣称 p50/p95 目标；`latency_probe` `--generate`/
  `--analyze` 离线合成延迟 WAV 单测与全部错误码；`bt_max_pending_packets`/
  `bt_iso_out_queue_max` 配置注入；`bt_stream_latency_byte` {16,32,64} 透传与
  默认 `0x20` 报文字节。
- [ ] 配置：旧 `DEFAULTS` 16 键与 `Config().data == DEFAULTS`、旧 set NaN/save
  `ValueError`、reset/save 默认结果、默认 argv 逐字不变；新键全部在
  `OPT_IN_DEFAULTS`/`CONFIG_SCHEMA`，默认不进 data；`Config.sanitize` 与
  set/update/load/reset/save 边界/回滚测试；`audio_capture_backend` 等枚举与
  `audio_capture_sink` 安全校验。
- [ ] 完整测试、`tools/ds5_benchmark.py --mode boundary --strict`、
  `--mode performance --strict` 与 baseline 旧确定性字段通过。

### 真机验收（hardware pending，0.4.0 不勾选）

- [ ] BT 真机 A/B（扫频/真实音效）后决定是否切 quality 默认；切默认需保留回退
  开关；确认无丢帧/异常噪声/省电门控回归。
- [ ] USB/BT 端到端延迟 p50/p95 实测（`latency_probe` 回环录制）与 `0x10`
  弱链路/长空闲恢复稳定性；达到评审目标（本 ADR 不预设数值）。
- [ ] BT 45k/真机 ≥10 min 漂移测量与校准阈值；真实控制器缓冲/Opus lookahead
  物理延迟确认。
- [ ] quality 下 255 阈值、dither/噪声整形的真机听感/手感收益与潜在高频
  噪声验证（是否改阈值/默认由实测决定）。

## 迁移与回退

- 所有新键默认等于旧行为（quality→legacy、dither/NS→none、遥测→off、
  latency byte→32、队列常量→3/4、capture→legacy、comp/speaker/waveform→
  off），默认不进入 `Config.data`；旧配置/旧保存文件无需迁移。
- 任何新能力可经配置一键回退；回退不改变旧 `DEFAULTS`/argv/六视图/旧 golden。
- `QualityHapticDownsampler` 选择在 Bridge/Engine 启动注入，不支持流中热切换；
  回退需重启流/引擎。
- 遥测/探针为旁路工具，关闭时零开销；未来若调整字段/ring 需升级
  `TELEMETRY_SCHEMA_VERSION` 并保持旧 schema 可读策略另定。

## 风险与未验证项

- FIR 设计指标（通带/阻带/群延迟）依赖离线设计工具与常量表校验；真实控制器
  3 kHz S8 内部处理未知，quality 主观收益需真机 A/B。
- dither/噪声整形在 8-bit 下的手感收益与高频噪声风险未验证；默认关闭。
- 延迟遥测只覆盖 host 侧，USB/BT 物理延迟、弱链路、长漂移均无实测；预算
  表中所有 `measured=False` 项不得当作验收数值。
- `latency_probe` `--analyze` 的阈值/错误码在合成数据上可测，真实声卡录制
  的时钟漂移/噪声鲁棒性未验证。
- 配置键数量多，需严格测试旧键 raw 契约与 `update` 回滚；否则可能破坏默认
  保存/边界行为。

## 参考

- `ds5/btcodec.py`（`HapticDownsampler`、`SpeakerReservoir`）、
  `ds5/btstream.py`（`BtStreamPipeline`、`HAPTIC_SILENCE_LEVEL`）、
  `ds5/hidproto.py`（`stream_report`、`haptics_only_report`、
  `STREAM_DEFAULT_LATENCY`）、`ds5/bridge.py`（`ISO_OUT_QUEUE_MAX`、
  `submit_iso_out`、`_iso_out_loop`）、`ds5/config.py`（`DEFAULTS`、`Config`）、
  `ds5/audio.py`（`AUDIO_LATENCY_MS`、`AUDIO_PROCESS_TIME_MS`、`PwOut`、
  `MonitorTap`）、`ds5/mic.py`（`MicBridge`）、
  `ds5/runtime_status.py`（六视图/`SCHEMA_VERSION`）、
  `tools/baseline_measure.py`
- 计划新增：`ds5/latency_telemetry.py`、`ds5/latency_budget.py`、
  `tools/latency_probe.py`、`tools/gen_haptic_fir.py`；计划修改
  `ds5/btcodec.py`/`ds5/btstream.py`/`ds5/bridge.py`/`ds5/engine.py`/
  `ds5/config.py`/`ds5/runtime_status.py`
- `docs/adr/0002-latency-and-clock-contract.md`、
  `docs/adr/0004-bt-downsample-quantization.md`、
  `docs/adr/0005-bt-stream-pipeline-boundary.md`、
  `docs/adr/0006-runtime-status-projection.md`、
  `docs/adr/0014-haptic-bus-waveform-assets-speaker-sync.md`
- `docs/roadmap-issues.md`（P0-02、P0-03、P0-04）

## 实现状态（0.3.10，部分）

- **P0-02（opt-in 已实现）**：`ds5/bt_haptic_fir.py` 与 `ds5/btcodec.py`
  `QualityHapticDownsampler` 实现直接 48k→3k 16:1（512 taps、16 phases×32、
  Kaiser β=5.65、cutoff 1200 Hz、Q1.23 int32/int64、round-half-away-from-zero、
  群延迟 255.5 样本=5.323 ms；TPDF dither 左右独立 PRNG、一阶误差反馈噪声整形
  默认关闭、零输入仅 `none/none` 全零；`flush`/`reset`/`close`）；`tools/gen_haptic_fir.py`
  通过 `--check`（校验和 `22f301df...`）；`tools/baseline_measure.py --section
  downsample-quality`、`tests/test_bt_haptics_quality.py` 与
  `tests/test_wave1_integration.py`（36 项）等覆盖；旧 `downsample`/旧默认 argv/
  golden 不变。离线实测（0.35 s baseline 口径，`tools/baseline_measure.py
  --section downsample-quality`；0.5 s 测试口径另有数值，不混用）：通带纹波
  0.014122 dB（相对 100 Hz 0.009488 dB）、≥1400 Hz 阻带衰减 60.377379 dB、
  100 Hz THD quality -43.035 dB vs legacy -42.359 dB（改善约 0.676 dB）、
  dither 左右相关系数约 0.0294、480 帧 p95≈0.06 ms。
  **残余噪声 caveat（与 ADR-0004 一致）**：`residual_rms` quality 0.2255 LSB vs
  legacy 0.1285 LSB，低电平 512/1024 同样更差；当前固定规格下“底噪优于旧实现”
  未达成，已如实记录，不宣称 noise 达标。默认仍为 `legacy`，真机 A/B 与切默认
  pending。
- **P0-03（host 侧离线已实现）**：`ds5/latency_telemetry.py`（仅标准库、默认关闭
  零计时/零分配、固定 600 ring、`TELEMETRY_SCHEMA_VERSION=1`、60 s host ppm、
  `time.monotonic_ns` 默认基准）、`ds5/latency_budget.py`（静态组件表、
  `measured=False`/`pending_hardware`、output process 规则
  `10 if latency==20 else max(1, latency//2)`）、`tools/latency_probe.py`
  （`--generate`/`--analyze` 合成标记 WAV、错误码；硬件录制 pending）、
  `RuntimeStatus.telemetry()` 独立视图（六视图/`SCHEMA_VERSION=1` 不变）、
  `AudioTuning` 配置透传（默认 20/10 argv 逐字不变）以及
  `bt_haptic_silence_level`/`bt_max_pending_packets`/`bt_iso_out_queue_max`/
  `bt_stream_latency_byte {16,32,64}`/quality/dither/NS 接线，Engine/MonitorTap/
  Bridge 遥测钩子；`tests/test_latency_telemetry.py`/`test_latency_budget.py`/
  `test_latency_probe.py`/`test_wave1_integration.py`（36 项）覆盖。全量 unittest
  **1669 tests OK（skipped=4）**，`tools/gen_haptic_fir.py --check`、
  `tools/ds5_benchmark.py --mode boundary --strict` 与 `--mode performance
  --strict` 通过。真机 USB/BT 端到端 p50/p95 与目标值仍 pending，不宣称达标。
- 本 ADR 状态保持 Proposed（部分实现，不代表验收完成）；原验收 checkbox 保持
  `[ ]`。

## 实现状态（0.4.0，Wave5 最终状态）

- **P0-02（quality opt-in，默认 legacy）**：`QualityHapticDownsampler` 保持
  opt-in，默认 `bt_haptics_downsampler='legacy'`，dither/噪声整形默认关闭；
  离线指标见上节（0.35 s baseline 口径），但 `residual_rms`/noise floor
  仍劣于 legacy（`0.2255 LSB` vs `0.1285 LSB`，THD 改善约 `0.676 dB`），
  原验收“底噪/噪声优于旧实现”未达成，不宣称 noise 达标；真机 A/B 与切默认
  pending；原验收 checkbox 保持 `[ ]`。
- **P0-03（host 侧测量/静态预算，0.4.0 完成离线范围）**：仅交付
  `LatencyTelemetry`、静态 `latency_budget.py`、`latency_probe.py`
  与队列/延迟字节配置透传；**无 p50/p95 延迟目标断言**，预算组件标注
  `measured=False`/`pending_hardware`；真实 USB/BT 端到端延迟、`0x10`
  弱链路/长空闲恢复、45k/BT ≥10 min 漂移 pending；原验收 checkbox
  保持 `[ ]`。
- **配置不变**：旧 `DEFAULTS` 16 键 + `OPT_IN_DEFAULTS`/`CONFIG_SCHEMA`
  34 个 opt-in 键（16+34）保持不变；新键默认不进 `Config.data`，旧默认
  argv/旧 golden/六视图/`SCHEMA_VERSION=1` 无回归（Wave5 只读审计确认）。
- **真机 pending**：BT 扫频/真实音效 A/B、quality 255 阈值与 dither/NS
  主观收益/高频噪声、切默认决策、USB/BT p50/p95 与评审目标、弱蓝牙链路/
  长空闲恢复、真实控制器缓冲/Opus lookahead 确认、45k/真机漂移。
- **状态**：本 ADR 保持 Proposed；原验收 checkbox 全部保持 `[ ]`；0.4.0 =
  offline foundation + opt-in，不是 issue-complete。

### USB/BT 回环测量步骤（hardware pending，真机后执行）

1. 生成标记：运行 `tools/latency_probe.py --generate marker.wav --markers
   markers.json` 输出 48 kHz stereo PCM16 合成标记 WAV 与 markers JSON
   （脉冲/短 burst，无版权素材）。
2. 回环录制：USB 与 BT 分开进行——USB 直连与蓝牙/桥接分别播放标记并录制
   实际输出；两次录制分别保存，不混用路径/采样率/声道信息，记录设备与
   负载环境。
3. 离线分析：对每份录制运行 `tools/latency_probe.py --analyze recorded.wav
   markers.json`，校验 48 kHz/stereo/finite/未削波并计算标记到达延迟
   p50/p95/max 与错误码。
4. 记录结果：分别记录 USB/BT 的 p50/p95/max、样本长度与失败错误码；
   覆盖静音门控/空闲恢复场景（含 0x32/0x36 省电切换后恢复）以及弱链路/
   长空闲恢复，不跨环境比较绝对数。
5. 上述步骤在真机后执行并向 `latency_budget.py`/路线图回填实测与评审目标；
   0.4.0 不宣称 p50/p95 目标达标，不伪造实测。
