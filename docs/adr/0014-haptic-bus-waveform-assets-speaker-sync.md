# ADR-0014: 触觉两层波形总线、素材播放与扬声器 cue 同步

- 状态：Proposed
- 日期：2026-12-24
- 关联 ADR：ADR-0001 触觉波形总线与素材播放、ADR-0002 延迟预算与样本时钟契约、
  ADR-0004 蓝牙触觉降采样与量化、ADR-0005 蓝牙音频/触觉流边界与所有权、
  ADR-0015 蓝牙高质量降采样器/延迟遥测/配置边界、
  ADR-0018 执行器响应校准模型与补偿位置
- 关联路线图：P0-01 全带宽触觉波形直通、P1-05 触觉素材播放引擎、
  P1-08 扬声器 × 触觉同步、P1-06 输出链位置
- 决策者：评审通过（critic APPROVE，v10）

## 背景与问题

- ADR-0001 决定引入 48 kHz 波形总线，但未冻结两层优先级、默认路径、source
  返回契约与淡入淡出/安全尾音公式；若把波形作为 `HapticMixer` 的第三个 Source，
  会与事件/DSP 的相对优先级和混合器 24 voice 上限纠缠，且难以保证默认路径
  逐样本不变。
- P1-05 素材播放需要严格 WAV 解析、路径/权限/大小安全、确定性变体、优先级/
  抢占、语音池、线程边界、Engine/CLI/UI 接入与无外部 wire；语音数需要与
  10 ms 块预算和现有事件/图层上限共同确定。
- P1-08 需要在不替换 Opus/重采样器的前提下，提供有界 cue 池、扬声器 ch0/1
  加性写入、触觉/扬声器延迟环、模式切换淡出清尾与离线时基模型；系统音频
  与触觉的端到端同步需要真机测量，不能宣称已完成。
- P1-06 的补偿器位置若直接在 `HapticMixer` 内实现会绕过 HapticBus 波形；需要
  固定输出链锚点 `HapticOutputStage`，使补偿与 P1-08 延迟环顺序可预测。

本 ADR 冻结 HapticBus/PcmStreamSource 状态机、P1-05 素材播放契约、P1-08
SpeakerCueLane/HapticDelayRing/真值表/时基，以及 `HapticOutputStage` 输出链
锚点；不声称代码已实现。

## 现状基线

- `ds5/engine.py` `_process_block`：DSP → `HapticMixer`（事件/层）→
  `_write_audio` 写 4 声道（ch2/3 触觉）；`_audio_loop` HOP=480（10 ms）。
- `ds5/dsp.py` 输出 3 载波合成；`ds5/event_synth.py` 低通约 340 Hz；
  `ds5/haptic_mixer.py` 固定 `MAX_VOICES=24`、每块最多 2 个 Event，无素材播放
  或波形 Source 接口。
- `ds5/btstream.py` 的 `BtStreamPipeline` 处理 BT `0x32/0x36`、Opus，并使用
  `ds5/btcodec.py` 的 `SpeakerReservoir`；BT 3 kHz S8 节拍 10.667 ms/64 B。
- `ds5/audio.py` 的 `PwOut`/`MonitorTap` 负责系统音频输出/采集；当前没有
  扬声器 cue lane、延迟环或离线扬声器时基模型。
- 默认 `haptics_enabled=True`、`speaker_enabled=True`，但没有
  `waveform_bus_enabled`/`haptic_waveform_enabled`/`speaker_cue_enabled` 等
  opt-in 配置键（见 ADR-0015）。
- 现有性能预算：默认 DSP strict/loose 与完整 Engine 块 p95 预算由
  `tools/baseline_measure.py`、`tools/ds5_benchmark.py` 度量；本 ADR 不引用
  未产生的实测数值。

## 决策

### 1. HapticBus 位置与两层优先级（P0-01/P1-05）

- 不重写 `HapticMixer`；`HapticBus` 放在 Engine `_apply_mixer()` 之后、
  `_write_audio()` 之前：
  `DSP + HapticMixer（事件/层）→ bed → HapticBus → HapticOutputStage →
  _write_audio`。
- 两层优先级固定：**`WaveformSource > legacy mixed bed`**（事件/DSP 相对优先级
  不变）；bus 不做事件/层的二次筛选。
- 默认 `waveform_bus_enabled=False`：不构造、不调用 bus，旧路径逐样本一致、
  零额外分配。
- 计划新增 `ds5/haptic_bus.py`：
  - `WaveformSource.render_at(start_sample, n) -> (left, right) | None`；
  - `HapticBus(rate=48000, crossfade_frames=240, sources=...)`，提供
    `add_source/remove_source/render(bed_l, bed_r, start_sample,
    render_waveform=True)/reset`；
  - 无 active source 且淡出完成时**原样返回 bed**（对象/逐样本/dtype 不变）；
  - active 时 source 汇总为 float32，与 bed 做 240 帧（5 ms）线性交叉淡化；
    `m=1` 后 waveform 独占输出。

### 2. 单次 limiter + raw residual 状态机（精确公式）

- 状态（跨块保持，支持任意块长 n）：
  - `m`：标量 [0,1]，波形混合权重；`bed_weight = 1 - m`，初始 0；
  - `residual_start`：每声道未限幅 raw 值；`residual_left`：0..240 剩余帧数；
  - `prev_active`：上一块是否有有效 source；`last_active_raw`：上一有效块末帧
    raw 合成值（未限幅）；`last_wave_out`：仅统计/测试用最近实际输出波形侧值，
    不作为下次限幅输入。
- **每帧先更新 `m` 再输出**：
  - active：`m = min(1.0, m + 1/240)`；
  - inactive：`m = max(0.0, m - 1/240)`。
  - 从 0 连续 240 帧 active 精确到 1（第 1 帧 1/240，第 240 帧 1.0）；从 1
    连续 240 帧 inactive 精确到 0（第 1 帧 239/240，第 240 帧 0.0）；短块
    48/100/480 按帧推进、跨块累计严格 240 帧。
- residual/safety tail：
  - 每帧 `res_k = residual_start * (residual_left / 240)`（`residual_left > 0`，
    否则 0）；使用后 `residual_left = max(0, residual_left - 1)`；
  - active→inactive 进入块前：`residual_start = last_active_raw`、
    `residual_left = 240`（即使之前 residual 未耗尽也重置为新的 240 帧 safety
    tail，有意行为）；
  - active 块：`raw_k = sum_sources_k + res_k`；`out_wave_k = limiter(raw_k)`
    （**全路径唯一一次 limiter**）；`out_k = out_wave_k * m_k + bed_k * (1 - m_k)`；
    块末 `last_active_raw = raw_{n-1}`、`last_wave_out = out_wave_{n-1}`；
  - inactive 块：`raw_k = res_k`；`out_wave_k = limiter(raw_k)`；
    `out_k = out_wave_k * m_k + bed_k * (1 - m_k)`；块末 `last_wave_out =
    out_wave_{n-1}`；
  - 四状态转移：
    - active→active：m 递增；residual 若 >0 继续衰减；更新 `last_active_raw`；
    - active→inactive：设置 residual 为 240 帧 safety tail；m 递减；不调用 source；
    - inactive→active：residual 从当前 `residual_left/start` 继续衰减；m 递增；
      `raw = sum + res`；更新 `last_active_raw`；
    - inactive→inactive：residual 继续衰减；m 递减；当 `m=0` 且
      `residual_left=0` 时直接原样返回 bed 并清状态，后续块保持。
  - limiter 为连续 knee，headroom 0.9：`|x| ≤ 0.9` 不变；`|x| > 0.9` 输出
    `sign(x) * (0.9 + 0.1 * tanh((|x| - 0.9) / 0.1))`。任何时刻只对 raw 应用
    一次，不存在 `limiter(limiter(...))`。
- 连续性与测试契约：
  - limiter 分量连续：active→inactive 首帧 `raw_0 = last_active_raw`，
    `limiter(raw_0)` 与上一块末帧 limiter 输出误差 ≤ 1e-6；
  - 混合输出首帧因 `m` 步进 1/240 产生的预期差：首帧等于公式期望（≤1e-6），
    或 `diff ≤ (|out_wave_last| + |bed_first|)/240 + 1e-6`；不要求整个输出
    首帧完全相等；
  - inactive→active 若 source 首帧非零，允许额外 `|source_first|/240` 变化，
    raw 分量仍连续；
  - 高幅值（>0.9，如 1.2/-1.5）在 active/source end/resume 均单次 limiter、
    无二次压缩、无 NaN、幅度不超 limiter 上限；
  - 异常/形状错/NaN/Inf：该块立即回退 bed（不输出 NaN），`m=0`、
    `residual_start=0`、`residual_left=0`、`prev_active=False`、
    `last_active_raw=0`，计 `error`（安全优先，不保证淡出）；
  - `render_waveform=False`/`pause()`：**暂停**——不调用 source、不更新
    m/residual/last_active_raw、不消费/不清 source 队列、不推进 voice；置
    `m=0/residual_left=0/residual_start=0/prev_active=False`，输出 bed（Engine
    禁用/校准 hold 输出 zeros 不变）；`_sink_mute` 走 pause 不清用户流；
    `resume()` 从当前 source 重新 0→1 淡入，不丢队列；
  - 只有 stop/teardown/显式 `bus.reset(clear_sources=True)` 清 source 队列/
    voice/tail/计数/gain。

### 3. PcmStreamSource 契约

- 固定 40 ms 预分配 ring；一把短 `Lock` 仅保护指针/队列；音频线程取走所需帧后
  立即释放，不跨音频处理持锁。
- 接口：`push(left, right)`（任意线程；等长 1-D int16/float32/64，转 float32；
  非有限/形状错 `ValueError`）、`finish`、`render_at(start_sample, n)`、`reset`、
  `status`。
- 渲染语义：
  - 未 push 或队列空且未 finish → 返回 `None`，累计 `underrun_events`（不返回
    零块、不保持 active）；
  - 队列有部分 `0 < k < n` 帧 → 消费 k 帧；剩余 `n-k` 帧不写纯零，而是从最后
    有效样本线性降到 0 的 **de-click ramp**（若最后样本为 0 则全零），
    `underrun_samples += n-k`，本块仍返回有效数组；下一块若空则 `None`；
  - `finish()` 后队列耗尽 → `None`（finish 只置结束标记，不立即清已排队数据）；
  - `reset()` 清队列/finish/计数（显式 stop）。
- 溢出 drop-oldest 计 `dropped_frames`；队列空未 finish 且之前 active → 下一块
  `None`，由 HapticBus 进入 safety tail 回退淡出，不把 bed 淡到静音。
- 溢出/underrun/异常计数经 `status` 与 telemetry 暴露；测试可用 fake source/
  同进程 probe 注入。

### 4. P1-05 素材播放（`WaveformPlayer`）

- `WaveformPlayer` 实现 `WaveformSource.render_at`，由 `HapticBus` 托管（不在
  `HapticMixer` 内加第三源，避免与两层优先级冲突）；有活动 voice（含抢占尾/
  淡出尾）返回 `(n,)` float32 对，无 voice 返回 `None`。
- 开关：`haptic_waveform_enabled=True` 开启素材/player API；实际渲染还要求
  `waveform_bus_enabled=True`，否则为 disabled；默认两者 `False` 逐样本不变。
  `haptic_waveform_enabled=True` 且 `haptic_assets_dir=''` → API 返回
  `asset_disabled/asset_dir_missing`，不崩溃。
- 素材解析 `ds5/wav_asset.py`（计划新增，仅标准库）：
  - 严格 RIFF/WAVE 解析：仅 PCM16/24/32 与 IEEE float32；EXTENSIBLE 校验
    GUID/valid bits/channel mask；48 kHz stereo；
  - 拒绝 truncated/非法 chunk 边界/奇数 pad 错误/重复 fmt-data/尾随数据；
    未知 chunk 安全跳过；24-bit 符号扩展正确；float 非有限/越界拒绝；
  - 稳定错误码 `asset_*`。
- 素材安全 `ds5/haptic_assets.py`（计划新增）：
  - 根目录 realpath、`O_NOFOLLOW`、`fstat`、owner/权限检查；文件数/单文件大小/
    时长/缓存字节上限；manifest schema1 ≤64 KiB，fail closed；
  - 变体确定性：seed + asset_id 哈希取模；仅用户自有/授权素材，不内置版权
    素材；测试使用合成 WAV。
  - 相关配置键见 ADR-0015：`haptic_assets_dir`、`haptic_asset_max_file_bytes`
    （默认 16 MiB）、`haptic_asset_max_duration_s`（30.0）、
    `haptic_asset_cache_bytes`（32 MiB）、`haptic_asset_max_files`（256）。
- 请求字段：`asset_id/variant('default'/'random'/'auto')/loop/
  loop_start_frame/loop_end_frame/intensity 0..1/pan -1..1/priority 0..10/
  fade_in_ms 0..1000/fade_out_ms 0..1000/seed 0..2^32-1`。
  - forward loop 接缝 5 ms 线性交叉淡化；包络 raised-cosine；pan 同
    `event_synth` balance；intensity 线性；循环点校验；确定性变体。
  - priority 抢占：同优先级不抢占；voice 上限
    `haptic_waveform_max_voices` 默认 **8**、硬上限 **8**，另加
    `MAX_PREEMPT_TAILS=4`（抢占/淡出尾音）；事件 24 voice、每块 2 event cap
    不变。
  - 每块 waveform start 上限 **2**，独立计数（不与 event cap 共享）；超限丢弃
    计 `dropped_waveform_starts/dropped_waveforms`；每块 drain 上限 8。
  - voice 共享不可变 `DecodedAsset` 引用，缓存淘汰不影响持有引用；缓存淘汰
    测试覆盖。
  - 每块音频线程无 I/O/JSON/解码/scipy；预分配 HOP 缓冲。
  - 语音数裁决：v1 草稿曾考虑 16，最终按 10 ms 块预算与最坏组合
    （24 event + 8 waveform + 4 tail + 8 layer ≤44 渲染单元）定为 **8 硬上限**；
    未来实测有余量再另立调整。
- 线程与 API：
  - 控制线程校验/解析/解码后生成不可变 `WaveformStart/Stop/StopAll` 命令，
    入有界 `deque(64)` + 短 Lock；队列满返回 `waveform_queue_full` 不阻塞；
  - 音频线程（bus 调用 `player.render_at/drain`）只短取队列锁、无 I/O；锁序
    `HapticBus/Engine audio -> player queue lock` 单向；
  - Engine API：`waveform_play/stop/stop_all/status/reload_assets`（控制线程，
    返回 id/错误）；
  - CLI：`ds5ctl waveform list|play|stop|status`（旧命令不变）；UI
    `haptic_page` 启用时试听区只调 Engine API；**不扩 wire/外部协议**。
- 探针工具 `tools/haptic_probe.py`：`--generate sweep` 生成 48k stereo 合成
  扫频/脉冲 WAV（20–1000/1500 Hz，线性/对数扫频，无版权），可供
  `ds5ctl waveform play` 或离线 HapticBus golden 使用；`--offline` 对 fake sink
  校验输出；真实 USB/BT 录制 pending。
- 性能与最坏组合预算（v5/v6/v7/v10 最终口径）：
  - **Engine 音频线程**：`tools/baseline_measure.py --section worst_case` 与
    `tests/test_worst_case_perf.py` 测**完整 `Engine._process_block` 入口到
    返回**（DSP+mixer+HapticBus+HapticOutputStage+`_write_audio`，含
    `_audio_io_lock`、cue drain/render、写入 fake out；不含 `_audio_loop`
    sleep/tap read）；单线程同步连续 2000 个 480 帧块（20 s 等效），不启动
    真实音频/后台线程；单列 `write_ms`（`_write_audio` 段）与 `cue_drain_ms`
    （块首 cue 命令 drain 段）子项，不重复相加。
  - 全 opt-in 组合：24 event voices + 8 waveform voices + 4 preempt tails +
    8 layers + 最大 compensation biquad/FIR + haptic delay ring + speaker cue
    enabled；**默认 waveform voice 8**；超限先优化，不得仅用测试组合降 voice 4
    掩盖默认 8 失败。
  - **Bridge/stream 线程分开**：`QualityHapticDownsampler.feed` 480 帧 p95
    ≤0.5 ms、48 帧 p95 ≤0.15 ms；`BridgeBackend.observe_parsed_block`（含
    quality feed/队列入队，fake clock/gain）480 帧 p95 ≤0.6 ms；
    `BridgeBackend.stream_step`（fake clock/writer）p95 ≤0.2 ms；不将 Bridge
    与 Engine 时间相加冒充单块延迟。
  - 阈值：默认关闭路径保持现有预算（loose p95 ≤9.5 ms / p99 ≤20.0 ms；
    strict p95 ≤4.0 ms / p99 ≤10.0 ms）；全 opt-in **loose p95 ≤9.5 ms /
    p99 ≤20.0 ms；`DS5_PERF_STRICT=1` 本开发机 strict p95 ≤6.0 ms / p99
    ≤10.0 ms**（不是 strict 4.0/12 ms）。
  - 环境与降级：测试/baseline JSON 记录 `DS5_PERF_STRICT`/loose 标记与 CPU
    型号/负载，阈值只在同一环境/同一口径断言，不跨环境比较绝对数。超限确定
    降级阶梯：先优化/复用缓冲 → 将 worst_case **测试组合** waveform voice
    8→4（仅测试组合，产品默认仍 8）→ 仍超限则报告并保持 opt-in 关闭；不得
    放宽阈值后宣称通过。
  - baseline 增加 `waveform` section（p50/p95/drops/确定性摘要）并输出
    `worst_case` 的 p50/p95/p99/RSS/drops；默认关闭逐样本 golden。

### 5. P1-08 扬声器 cue 同步（`SpeakerCueLane`/`HapticDelayRing`）

- 计划新增 `ds5/speaker_sync.py`：
  - `DelayRing`：固定最大 200 ms（9600 帧@48k）+ 块余量，仅正向延迟（不能
    提前）；超界 clamp 计 `delay_clamped`；
  - `SpeakerCueLane`：`enqueue/start_sample/render_at/set_enabled/reset`；
    插入 Engine `_write_audio()` ch0/1（USB 与 BT 同一 PwOut→USB 或虚拟 USB→
    ISO OUT ch0/1），不改 `BtStreamPipeline` speaker 输入解复用。
- 默认 `speaker_cue_enabled=False` 时 ch0/1 恒 zeros 且不调用 lane，逐字节回归。
- cue **加性混入** ch0/1，不替换系统音频；`speaker_enabled=false`/`_sink_mute`/
  校准 hold/关闭时跳过并清 queue；UAC gain/mute 与系统音频共享。
- Engine 公共 API（仅控制线程调用）：
  - `schedule_speaker_cue(left, right, *, start_sample=None, gain=1.0) -> token`；
  - `cancel_speaker_cue(token)`、`clear_speaker_cues()`、`speaker_cue_status()`；
  - 样本为等长 1-D int16/float32/64，长度 ≤2 s（96000 帧@48k），复制进
    `SpeakerCueLane`；`start_sample=None` 表示下一可播放块，显式样本必须在
    当前时钟之后（迟到丢弃计 `late_cues`）。
- 有界内存与队列：
  - 单条 cue 最大 2 s=96000 帧@48k；lane 总容量 **480000 帧**（10 s，float32
    双声道约 3.84 MB）；命令队列 **64** 条；
  - 控制线程按需复制到有界池（总字节 ≤3.84 MB，不使用固定 480k 预分配大
    数组）；超单条/总量/队列 → 拒绝并返回错误码 `speaker_cue_too_long`/
    `speaker_cue_memory_full`/`speaker_cue_queue_full`，不淘汰已排队 cue；
  - 音频线程块首 drain ≤4 命令，不分配、不 I/O；固定锁序
    `Engine audio -> cue lock` 单向；
  - `token` 为从 1 递增的 int，永不复用；
  - `cancel_speaker_cue(token)`：尚未开始（仍在队列/未进入渲染）→ 直接移除，
    计 `cancelled_queued`，不发 fade；正在播放 → 5 ms fade-out 后移除，计
    `cancelled_playing`；`clear_speaker_cues()` 立即清（stop/teardown）；
    cancel 不阻塞控制线程。
- `speaker_cue_status()` 固定字段：
  `cue_enabled, sync_enabled, sync_target`（auto 解析后的 `'haptic'|'speaker'`
  或 `'none'`）, `sync_side`（实际生效侧 `'haptic'|'speaker'|'none'`）,
  `sync_noop_no_cue, queued, playing, total_frames, cancelled_queued,
  cancelled_playing, late_cues, delay_clamped`。注意 `capture_mode` 是采集
  侧（ADR-0017）命名，与 `sync_side` 分离。
- 延迟方向与目标：仅正向。`speaker_sync_target` 取 `'auto'`（默认）/
  `'speaker'`/`'haptic'`：
  - `target='haptic'` 延迟触觉输出（`HapticDelayRing`，可控）；
  - `target='speaker'` 只延迟 cue（明确限制：本应用不能延迟外部系统音频；
    系统音频与触觉同步测量 pending）；
  - `auto` 基于离线模型（legacy 或 quality FIR 群延迟 5.323 ms、Opus
    lookahead、10.667 ms 节拍）选择延迟较快侧；差值 clamp 200 ms 计
    `delay_clamped`；USB 系统输出真实延迟未知，auto 取 0 或手动，真机后填；
  - `speaker_cue_delay_ms`（0..200 手动）仅在 `speaker_sync_enabled=True` 时
    对 `speaker_sync_target` 选定侧施加额外延迟（haptic → 延迟触觉；speaker/
    auto 选 speaker → 延迟 cue）；sync 关闭时忽略；超界 clamp 计
    `delay_clamped`。
- 真值表：

  | `speaker_cue_enabled` | `speaker_sync_enabled` | 行为 |
  |---|---|---|
  | `False` | `False` | 默认；ch0/1 全零、不 delay haptic、不调用 lane |
  | `True` | `False` | cue 写入 ch0/1，无延迟；`speaker_cue_delay_ms` 忽略 |
  | `False` | `True` | 仅 `target=haptic` 或 `auto` 选 haptic 时启用 `HapticDelayRing`；`target=speaker` 无 cue 可延迟 → 效果为空并标记 `sync_noop_no_cue`；`auto` 按离线模型，若选 speaker 无 cue → `sync_side='none'`、`sync_noop_no_cue=True`，不延迟 haptic（除非显式 `target=haptic`） |
  | `True` | `True` | cue 活动；`target=haptic` 延迟 haptic 输出，`target=speaker` 延迟 cue，`auto` 按离线模型选；手动 `speaker_cue_delay_ms>0` 覆盖 auto 差值（仍 clamp 200 ms）；全部组合经 `speaker_cue_status()` 可读 |

- 模式边界：
  - 关闭/`speaker_enabled=false`/`_sink_mute`/音频关闭：对 speaker cue 做
    5 ms fade-out 后清 cue ring（stop/teardown 可立即清）；
  - BT `FULL/HAPTICS/IDLE` 由 mode_provider/缓存每块读取：HAPTICS/IDLE 暂停
    speaker cue、fade-out 清 speaker cue 队列；回 FULL 5 ms fade-in 并丢弃
    `due < 当前样本` 的迟到 cue；`SpeakerReservoir` 既有边界 reset 保持；
  - `target=haptic`：BT `HAPTICS→FULL` 保持（触觉仍流）；进入 IDLE/stop/
    disable/hold/sink mute/音频重开：对延迟输出 5 ms fade-out 后清空
    `HapticDelayRing`，恢复时从空 ring 起步；`FULL↔HAPTICS` 不重置 haptic
    delay（触觉连续），但 `SpeakerCueLane` 按旧规则 HAPTICS/IDLE fade-out 清
    speaker cue 队列；
  - `target=speaker`：HAPTICS/IDLE 时 cue fade-out 清队列；回 FULL 5 ms
    fade-in，丢弃 `due < 当前样本` 的迟到 cue。
- 45 kHz/Opus 时基：
  - 不替换 Opus/重采样器；离线 `speaker_timebase` baseline 记录 48k 输入 /
    45k reservoir / Opus packet 率 / nominal 48k 480 samples/包 / 10.667 ms 差 /
    `get_lookahead` / 首包延迟；明确 45k 有效流率与 48k 标称标签；
  - 真机校准与偏差阈值 pending；`SpeakerReservoir` 既有边界 reset 保持。
- 范围修订：P1-08 离线完成 = cue lane + `HapticDelayRing` + 离线 timebase
  模型；系统音频（PipeWire 系统输出）与触觉的端到端同步、真机延迟阈值、
  45k/Opus 校准 **pending**；系统音频同步真机 pending（路线图同步改写）。

### 6. 输出链锚点 `HapticOutputStage`（P1-06/P1-08 顺序）

- 计划新增 `ds5/haptic_output_stage.py`：`HapticOutputStage` 默认 identity/
  no-op；Engine `_process_block` 在 HapticBus 之后、`_write_audio` 之前调用
  `self._output_stage.process(left, right, start_sample)`。
- 固定顺序：
  `DSP → HapticMixer → HapticBus（启用时；否则 bed=mixer 输出）→
  ActuatorCompensator（P1-06，opt-in 匹配 profile）→ 最终 limiter →
  HapticDelayRing（P1-08，target=haptic 且 sync 启用时，位于 stage 末尾）→
  _write_audio → SpeakerCueLane 混入 ch0/1 → clip[-1,1]`。
- Engine 仅在 `self._output_stage is not None and self._output_stage.enabled`
  时调用；默认 disabled 无调用/无对象分配，关闭时逐样本不变。P1-06 详细
  限幅顺序与旁路规则见 ADR-0018；P1-08 不再改动前级锚点顺序。

## 验收标准（分层）

### 离线验收（0.4.0 目标）

- [ ] HapticBus：默认 `waveform_bus_enabled=False` 不构造/不调用，旧路径逐
  样本一致；无 active source 返回 bed 原对象；`WaveformSource > bed` 两层
  优先级；240 帧精确 m=1/0（第 239 帧未完成）；短块 48/100/480 累计一致；
  高幅值 >0.9 单次 limiter；active→inactive/inactive→active 连续性契约
  （limiter 分量 ≤1e-6、混合输出公式期望）；residual 未耗尽时结束；多 source
  聚合；异常/NaN/形状错立即回退 bed；pause/resume 数据保留；reset(clear_sources)
  清队列；`_sink_mute` 走 pause；`haptics_enabled=false`/校准 hold 输出不变。
- [ ] PcmStreamSource：start-before-data、空队列返回 None 计 underrun、partial
  块 de-click ramp、finish 后耗尽 None、溢出 drop-oldest、reset、无跨音频锁、
  同进程 probe/fake source 测试。
- [ ] P1-05 解析/安全：WAV 格式矩阵（PCM16/24/32、float32、EXTENSIBLE、
  truncated/边界/奇数 pad/重复 fmt-data/未知 chunk/尾随数据/24-bit 符号
  扩展/非有限/越界）与 `asset_*` 错误码；根目录/O_NOFOLLOW/fstat/owner/权限/
  TOCTOU/manifest schema1 fail closed/大小/时长/文件数/缓存上限；合成 WAV 测试，
  无版权素材。
- [ ] P1-05 播放：请求字段校验/循环接缝 5 ms 交叉淡化/包络/pan/intensity/
  确定性变体/priority 抢占（同优先级不抢）/8 voice+4 tails 上限/每块 start
  cap 2 独立计数/drain cap 8/缓存淘汰保留持有引用/无每块 I/O/队列满错误；
  Engine API/CLI/UI 接入；`asset_disabled/asset_dir_missing`；不扩 wire；
  默认关闭逐样本 golden；`haptic_probe` 合成扫频与 `--offline` 测试；
  baseline `waveform` 输出与 `worst_case` 组合预算（默认 voice 8 + 4 tails +
  24 event + 8 layers + 最大 compensation + haptic delay ring + speaker cue）。
- [ ] `worst_case` 性能：`tools/baseline_measure.py --section worst_case` /
  `tests/test_worst_case_perf.py` 测完整 `Engine._process_block`（含
  `_write_audio`/cue/fake out，2000×480 帧、单线程、无后台线程；`write_ms`/
  `cue_drain_ms` 单列不重复相加），全 opt-in 组合默认 voice 8；阈值默认关闭
  loose 9.5/20.0、strict 4.0/10.0，全 opt-in loose 9.5/20.0、strict
  `DS5_PERF_STRICT=1` 6.0/10.0；Bridge feed/observe_parsed_block/stream_step
  分开测（0.5/0.15、0.6、0.2 ms）；环境标记与降级阶梯（先优化 → 仅测试组合
  voice 8→4 → 报告并保持 opt-in 关闭）与“不得放宽阈值/不得掩盖默认 8 失败”
  断言。
- [ ] P1-08：默认 ch0/1 逐样本零；cue 加性无截断/NaN；有界池 480000 帧/
  单条 2 s/队列 64 与错误码；无固定大数组/总内存 ≤3.84 MB；锁序单向；
  delay 0/200/clamp/迟到丢弃/reset；四组合真值表；`sync_side/sync_noop_no_cue`
  一致；cancel queued/playing 语义与 `clear`；mute/speaker_enabled/hold/
  HAPTICS↔FULL 淡出清尾与回 FULL 丢弃迟到；target=haptic ring 模式边界；
  45k/Opus 离线 timebase 确定性；`SpeakerReservoir`/Opus 未改。
- [ ] 输出链：`HapticOutputStage` 默认 disabled 无分配/无调用；bus 之后、
  `_write_audio` 之前；P1-06 compensation 与 P1-08 delay ring 顺序测试；默认
  关闭逐样本不变；`tools/baseline_measure.py` 新增 sections 与旧确定性字段
  不变；完整测试/benchmark 通过。

### 真机验收（hardware pending，0.4.0 不勾选）

- [ ] 真实素材/扫频经 USB 与 BT 输出听感、无爆音/丢帧/欠载；长跑/省电门控。
- [ ] USB/BT 真实端到端延迟与波形/素材延迟测量。
- [ ] 至少一台 DualSense 实测频响/削波/热（P1-06 所需；P1-05 真实素材听感）。
- [ ] 真实扬声器 + 触觉同步：系统音频（PipeWire 系统输出）与触觉端到端同步、
  真机延迟阈值、45k/Opus 校准、长漂移。
- [ ] 真机 BT 模式切换/空闲恢复下 cue fade/清尾无爆破音。

## 迁移与回退

- 所有新能力默认关闭：`waveform_bus_enabled=False`、
  `haptic_waveform_enabled=False`、`speaker_cue_enabled=False`、
  `speaker_sync_enabled=False`、`speaker_sync_target='auto'`、
  `speaker_cue_delay_ms=0`、`haptic_assets_dir=''`（详见 ADR-0015）；关闭时
  不构造/不调用新对象，保持 v0.3.8 逐样本/逐字节输出。
- 迁移顺序按最终 Wave 映射：Wave0 `0.3.9`、Wave1 `0.3.10`、Wave2 `0.3.11`
  （P0-04a/P2-10 Stage A）、Wave3 `0.3.12`（P1-07/P0-04b/P0-01 HapticBus）、
  Wave4 `0.3.13`（P1-05/P1-06/P1-08/P2-09）、Wave5 `0.4.0`；其中 HapticBus
  在 Wave3（0.3.12）落地，Wave4（0.3.13）依次 P1-05（HapticBus/Engine/CLI/UI）
  → P1-06（HapticOutputStage/Engine）→ P1-08（stage 延迟尾 + Engine
  `_write_audio` cue/API）→ P2-09；每个子步独立跑全量测试/baseline。
- 回退：配置切回关闭即回到旧路径；不修改 `HapticMixer`/`HapticSynth`/
  `SpeakerReservoir`/Opus；素材/WAV 模块为新增叶子，回退可停止调用但保留
  已有素材文件。

## 风险与未验证项

- HapticBus 状态机跨块/短块数量多，需严格单测覆盖；residual 重置于 active→
  inactive 未耗尽时是有意行为，需测试锁定避免误改。
- P1-05 素材安全/TOCTOU/缓存淘汰引用/Voice 抢占复杂，需全矩阵测试；真实素材
  听感与省电门控未验证；voice 8 为默认且硬上限，全 opt-in worst_case 超限时
  先优化/复用缓冲，不得仅用测试组合降 voice 4 掩盖默认 8 失败，也不得放宽
  阈值后宣称通过。
- P1-08 系统音频不能由本应用延迟，`auto` 仅基于离线模型；真机 USB 系统输出
  延迟/45k-Opus 偏差与长漂移未知；cue 内存上限与 flush 行为需压力测试。
- `HapticOutputStage` 当前仅默认 no-op；P1-06/P1-08 全 opt-in 组合性能需按
  worst_case 基准验证（Engine 完整 `_process_block` 2000×480 帧单线程/fake
  out；Bridge feed/observe_parsed_block/stream_step 分开）；超限时按确定降级
  阶梯（优化/复用缓冲 → 仅测试组合 voice 8→4 → 报告并保持 opt-in 关闭）
  处理，不得放宽阈值或掩盖默认 voice 8 失败。
- 本 ADR 无实测数据；真实素材、延迟、同步阈值与听感均待真机验证。

## 参考

- `ds5/engine.py`（`_process_block`、`_apply_mixer`、`_write_audio`）、
  `ds5/haptic_mixer.py`、`ds5/btstream.py`（`BtStreamPipeline`）、
  `ds5/btcodec.py`（`SpeakerReservoir`、`HapticDownsampler`）、
  `ds5/audio.py`（`PwOut`、`MonitorTap`）、`ds5/hidproto.py`
- 计划新增：`ds5/haptic_bus.py`、`ds5/wav_asset.py`、`ds5/haptic_assets.py`、
  `ds5/waveform_player.py`、`ds5/speaker_sync.py`、`ds5/haptic_output_stage.py`、
  `tools/haptic_probe.py`
- 性能/基线：`tools/baseline_measure.py`（`waveform`/`worst_case` sections）、
  `tests/test_worst_case_perf.py`、`tools/ds5_benchmark.py`
- `docs/adr/0001-haptic-waveform-bus.md`、`docs/adr/0005-bt-stream-pipeline-boundary.md`、
  `docs/adr/0015-quality-bt-downsampler-latency-telemetry-config.md`、
  `docs/adr/0018-actuator-response-calibration.md`
- `docs/roadmap-issues.md`（P0-01、P1-05、P1-06、P1-08）

## 实现状态（0.3.12，P0-01 HapticBus 离线部分）

- **`ds5/haptic_bus.py`（新增）**：
  - `WaveformSource` 协议与 `HapticBus`：240 帧逐帧 `m` 交叉淡化、raw
    residual 状态机、全路径单次 limiter、safety tail、active↔inactive
    连续性；短块（按帧累计）、高幅值、NaN/Inf/形状异常回退 bed；多 source
    聚合、`pause`/`resume`、`reset(clear_sources)`；无源且尾部耗尽时原样
    返回 bed（对象/逐样本/零拷贝）。
  - `PcmStreamSource`：40 ms 预分配 ring、短锁仅保护指针/复制、溢出
    drop-oldest、`finish`、partial 块线性 de-click ramp、underrun 计数。
- **Engine 集成（`ds5/engine.py`）**：默认 `waveform_bus_enabled=False`
  不创建/不调用 bus，逐样本与旧路径一致；启用时在 start 与音频重开按配置
  创建，`_process_block` 在 DSP→mixer 之后、`_write_audio` 之前以块起始
  `SampleClock.position` 调用 `bus.render`；`haptics_enabled=False`/校准
  hold 时 `pause` 不消费 source；`_sink_mute` 以 `render_waveform=False`
  不消费；默认关闭无额外开销。
- **测试与范围**：新增 `tests/test_haptic_bus.py`、
  `tests/test_haptic_bus_limiter_once.py`、
  `tests/test_haptic_bus_ramp_short_blocks.py`、
  `tests/test_haptic_bus_source_end.py` 与
  `tests/test_wave3_engine_integration.py`（38 项）；默认关闭逐样本不变。
  全量 unittest **2009 tests OK（skipped=5；本机 venv 复跑 skipped=13，
  差异为 PyGObject/可选硬件 smoke 跳过）**，`git diff --check` 通过；原验收
  checkbox 保持 `[ ]`。**P1-05 素材播放/`WaveformPlayer` 与 P1-08
  扬声器 cue 仍 Wave4 未实现**；真机 USB/BT 实录、延迟与听感仍 pending。
  本 ADR 状态保持 Proposed。
