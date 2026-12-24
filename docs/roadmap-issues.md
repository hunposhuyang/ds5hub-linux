# v0.4.0 官方级地基对齐 · Issue 清单（10 项）

> 里程碑：`v0.4.0 官方级地基对齐`。本文件是可直接拆成 GitHub Issues 的清单；
> 所有“现状数据”应先由 `tools/baseline_measure.py` 跑出并保存，改造后用同一命令对比。
> 相关决策见 `docs/adr/`。标签建议：`foundation`、`haptics`、`transport`、`scheduling`、
> `hardware`、`docs`、`P0/P1/P2`。

## v0.4.0 验收口径图例

- **离线完成**：0.4.0（Wave0–Wave5）交付的离线实现、文档、配置 schema 与测试；
  可在无硬件环境复现，不代表真机体验已验收。
- **真机待验（hardware pending）**：需要真实控制器、真实蓝牙/音频环境或录制/
  测量才能关闭的验收项；**原验收 checkbox 保持 `[ ]`**，0.4.0 不勾选，不得
  伪造实测。
- **明确延期**：不在 0.4.0 交付，明确后续版本（当前为 P2-10 Stage B/C → v0.5.x）。
- **重要口径**：**v0.4.0 = offline foundation + opt-in 能力完成，不是
  issue-complete**。默认行为保持 v0.3.8 逐样本/逐字节一致；所有新能力默认关闭
  或通过 opt-in 配置启用。路线图 10 项 Issue 的完成定义（含真机项）需真机验收
  后才能关闭；本文件“v0.4.0 状态”只描述离线范围、pending 与延期，不修改原始
  验收文本的未勾选状态。
- 版本节奏：Wave0 `0.3.9`（ADR/roadmap/配置 schema）→ Wave1 `0.3.10` →
  Wave2 `0.3.11` → Wave3 `0.3.12` → Wave4 `0.3.13` → Wave5 `0.4.0`（只做集成
  审计/默认关闭回归/baseline/文档与 ADR 状态，无新功能）。
- 全局真机 pending 清单：P0-01 USB/BT 实录/素材/延迟；P0-02 BT A/B/切默认；
  P0-03 USB/BT p50/p95/0x10 弱链路；P0-04 并发/内核 FF 实测；P1-05 真实素材
  USB/BT 听感/长跑/省电；P1-06 至少一台 DualSense 实测频响/补偿前后/热/削波；
  P1-07 真实 PipeWire 采集/端到端延迟/USB-BT/ALSA 回归/真实 pw-dump fixture；
  P1-08 真机同步阈值/45k-Opus 校准/长漂移；P2-09 真机模式字节 capture/共存；
  P2-10 双真实控制器。
- 关联决策：ADR-0012（验收口径与 P2-10）、ADR-0013（所有权/ControlSink/P2-09）、
  ADR-0014（波形总线/素材/cue 同步）、ADR-0015（quality 降采样/遥测/配置）、
  ADR-0016（due_sample/capability/时钟原点）、ADR-0017（采集策略/纯 PipeWire）、
  ADR-0018（执行器响应校准）。

## P0 · 体验上限地基

### P0-01 · 全带宽触觉波形直通

- **标签**：foundation, haptics, transport, P0
- **关联 ADR**：ADR-0001、ADR-0014
- **问题**：现有触觉只有音频 DSP 三载波合成（65/115/165 Hz）和事件合成（~340 Hz
  低通），没有任意 48 kHz PCM/素材波形直达手柄的通用通道；DSP 是唯一来源。
- **范围**：
  - 定义内部统一触觉样本格式与 Source 接口（DSP、事件合成、波形素材/流）；
  - 新增一条 48 kHz 双声道 PCM → USB 4 声道（2/3 声道）与 BT `0x32/0x36` 的直通路径；
  - 保留现有默认行为，特性开关控制新路径；提供离线 golden vector 测试。
- **不做**：游戏素材库、单游戏适配、修改 HID 报文/USB 描述符。
- **验收标准**：
  - [ ] 48 kHz 正弦扫频与一个真实素材可分别经 USB 与 BT 正常输出，无爆音/丢帧；
  - [ ] 默认配置下旧 DSP/事件输出与 v0.3.0 一致（可回退开关）；
  - [ ] 有 `baseline_measure.py` 前后对比与新增单测。
- **依赖**：P0-02（BT 质量）、P0-04（调度/仲裁接口）。
- **实机验证**：USB 直连与 BT 桥接分别录制/听感验证，记录输出波形与延迟。

#### v0.4.0 状态

- **离线部分（0.3.12 Wave3 已实现，默认关）**：按 ADR-0014 落地
  `ds5/haptic_bus.py`：`WaveformSource`、`HapticBus`（位于
  `_apply_mixer()` 之后、`_write_audio()` 之前，两层优先级
  **`WaveformSource > legacy mixed bed`**；不重写 `HapticMixer`；包含
  240 帧逐帧 `m`、raw residual/单次 limiter/safety tail、active↔inactive
  连续性、短块/高幅值/NaN 异常回退、多源、pause/resume/
  `reset(clear_sources)`、无源原样返回 bed 零拷贝）与 `PcmStreamSource`
  （40 ms ring/短锁/drop-oldest/finish/partial de-click ramp/underrun
  计数）。Engine 在 start/音频重开按配置创建，`_process_block` 在
  DSP→mixer 之后、`_write_audio` 前以块起始 `SampleClock.position` 调用
  `bus.render`；禁用/校准 hold pause 与 `_sink_mute` `render_waveform=False`
  不消费 source。**默认 `waveform_bus_enabled=False`**，不创建/不调用
  bus，旧 DSP/事件输出与 v0.3.8 逐样本一致（原验收中的 v0.3.0 对比以
  当前 0.3.8 基线继续跟踪）；`tests/test_haptic_bus*.py` 与
  `tests/test_wave3_engine_integration.py`（38 项）覆盖。**P1-05 素材
  播放/`WaveformPlayer` 与 P1-08 扬声器 cue 仍 Wave4 未实现**；
  `tools/haptic_probe.py` 与离线 golden/baseline 对比随 Wave4 补齐。
- **验收口径修订（v0.4.0）**：原验收第 1 条“真实素材经 USB 与 BT 正常输出”为
  **真机 pending**；0.4.0 离线仅以合成/fake source 单测验证 HapticBus 与
  Engine 集成输出路径，不宣称真机无爆音/丢帧。
- **真机 pending（不勾选原 checkbox）**：48 kHz 扫频与真实素材经 USB/BT 实录
  与听感、无爆音/丢帧、真实延迟；长跑/省电门控。
- **延期项**：无（素材播放细节归 P1-05）。

### P0-02 · 高品质蓝牙降采样链

- **标签**：foundation, haptics, transport, P0
- **关联 ADR**：ADR-0004、ADR-0015
- **问题**：`HapticDownsampler` 目前 48k→45k 线性插值 → 15:1 求和后 `/3840` 截断到
  S8（等价于先 `/15` 再 `/256`），无抗混叠 FIR、无 dither/噪声整形，量化/混叠失真
  限制蓝牙体验上限。
- **范围**：实现高质量抗混叠多相重采样 48k→3k（或兼容 45k reservoir 帧节拍）；
  舍入替代截断；评估 TPDF dither + 误差反馈噪声整形；保留 64 B/32 帧/10.67 ms 节拍。
- **不做**：修改 BT 报文格式/CRC/包频/固件；改变 USB 路径。
- **验收标准**：
  - [ ] 基线脚本中 100 Hz–1 kHz 频响、THD/底噪优于旧实现（记录前后值）；
  - [ ] 输出包大小/帧率与现有 `0x32/0x36` 对齐；
  - [ ] 离线频响/失真/golden vector 测试通过；实机 A/B 后可切默认且保留回退开关。
- **依赖**：无（先做基线测量即可启动）。
- **实机验证**：蓝牙下对比扫频/真实音效，检查无丢帧、无异常噪声。

#### v0.4.0 状态

- **离线部分（0.3.10 Wave1 已实现，opt-in）**：opt-in
  `QualityHapticDownsampler` 已落地：`ds5/bt_haptic_fir.py`（512 taps/16
  phases×32、Kaiser β=5.65、cutoff 1200 Hz、Q1.23 int32/int64、
  round-half-away-from-zero、群延迟 255.5 样本=5.323 ms）与
  `ds5/btcodec.py`（直接 48k→3k 16:1、512 帧→32 帧/64 B、TPDF dither 左右
  独立 PRNG、一阶误差反馈噪声整形默认关闭、零输入仅 `none/none` 全零；
  flush/reset/close 语义）；`tools/gen_haptic_fir.py`（`--check` 通过，校验和
  `22f301df...`）、`tools/baseline_measure.py --section downsample-quality` 与
  独立 golden、`tests/test_bt_haptics_quality.py`、`tests/test_wave1_integration.py`
  （36 项）等；门控与 codec 解耦（`bt_haptic_silence_level` 默认 255，保留旧类
  属性）；旧 `downsample`/旧默认 argv/golden 不变；启动构造注入、不支持流中
  热切换。**默认仍为 `legacy`**（`bt_haptics_downsampler='legacy'`，非法→
  legacy）。
- **实测与未达成子项（如实记录）**：通带纹波 0.014122 dB（相对 100 Hz
  0.009488 dB）、≥1400 Hz 阻带衰减 60.377379 dB；100 Hz THD quality -43.023 dB
  vs legacy -42.358 dB（改善约 0.676 dB）；dither 左右相关系数约 0.0294；480
  帧 p95≈0.06 ms。但 `residual_rms` quality 0.2251 LSB vs legacy 0.1285 LSB，
  低电平 512/1024 同样更差——**固定规格下原验收“底噪/噪声优于旧实现”子项
  未达成，已记录，不宣称 noise 达标**；原验收 checkbox 保持 `[ ]`。
- **验收口径修订（v0.4.0）**：原验收第 3 条“实机 A/B 后可切默认”修订为：
  0.4.0 **不切默认**，保持 legacy 默认并保留回退/选择开关；切默认需真机 A/B
  后再评估。
- **真机 pending（不勾选原 checkbox）**：BT 扫频/真实音效 A/B（听感/无丢帧/
  无异常噪声）、弱蓝牙链路与省电门控回归、切默认决策；dither/噪声整形主观
  收益与高频噪声验证。
- **延期项**：无（切默认不属 0.4.0 交付）。

### P0-03 · 低延迟与缓冲工程

- **标签**：foundation, haptics, scheduling, P0
- **关联 ADR**：ADR-0002、ADR-0015
- **问题**：当前延迟预算缺少测量与约束：HOP 10 ms、PwOut/Pacat latency 20 ms +
  process 10 ms、控制器缓冲 `STREAM_DEFAULT_LATENCY=0x20`（注释约 40 ms）、
  桥接队列/10.67 ms 节拍等叠加，可能 70–100 ms 量级。
- **范围**：建立端到端延迟测量方法（USB/BT 分开）；把控制器缓冲深度/主机缓冲/
  队列参数纳入配置并试点更小值（先实测 `0x10`）；明确延迟预算并消除不必要排队。
- **不做**：牺牲稳定性/省电门控；未经实机验证直接改默认缓冲。
- **验收标准**：
  - [ ] 记录改造前/后的 USB 与 BT 端到端延迟 p50/p95；
  - [ ] 达到评审确定的延迟目标，空闲静音门控/0x32 行为不回退；
  - [ ] 弱蓝牙链路/长时间空闲后恢复无丢帧或爆音。
- **依赖**：P0-04（时钟契约）、P0-02（降采样时序不变）。
- **实机验证**：回环/时间戳脚本测延迟，覆盖 USB、BT、空闲恢复与省电模式切换。

#### v0.4.0 状态

- **离线部分（0.3.10 Wave1 已实现）**：host 侧测量与配置基础已交付：
  - 独立 `ds5/latency_telemetry.py`（仅标准库、默认关闭零计时/零分配、固定
    600 ring、`RuntimeStatus.telemetry()` + `TELEMETRY_SCHEMA_VERSION=1`，
    不扩 17 键/9 键/六视图；60 s host ppm、`time.monotonic_ns` 默认基准；
    `block_process_ms`/`write_ms`/`cue_drain_ms`/`due_latency_samples`/
    `iso_queue_age_ms` 等口径）；
  - `iso_out_queue` 保持 `deque[bytes]` 形状 + 并行 `_iso_out_meta`，外部直接
    append/pop 时 `age_available=False` 不抛异常；
  - 静态预算模型 `ds5/latency_budget.py`（组件表含 `measured=False`/
    `pending_hardware`，output process 规则 `10 if latency==20 else
    max(1, latency//2)`，不宣称数值目标）；
  - `tools/latency_probe.py`（`--generate` 合成标记 WAV/JSON、`--analyze`
    离线分析 p50/p95/max 与错误码；真实硬件录制 pending）；
  - `AudioTuning` 配置透传（默认 20/10 argv 逐字不变）与队列/延迟字节配置：
    `bt_haptic_silence_level`、`bt_max_pending_packets`、`bt_iso_out_queue_max`、
    `bt_stream_latency_byte {16,32,64}`、quality/dither/NS 接线；Engine/
    MonitorTap/Bridge 遥测钩子；`tests/test_wave1_integration.py`（36 项）与
    `tests/test_latency_telemetry.py`/`test_latency_budget.py`/`test_latency_probe.py`
    覆盖；
  - 默认 argv（PwOut/MonitorTap/MicBridge）与门控/0x32 行为逐字不变。
- **验收口径修订（v0.4.0）**：**不宣称 p50/p95 目标达标**；原“记录改造前/
  后 USB 与 BT 端到端延迟 p50/p95”“达到评审确定的延迟目标”保留为真机项，
  0.4.0 只交付测量能力 + 静态预算 + 配置透传，无 p50/p95 目标断言；`0x10`
  仅作为可选配置值经实机验证后使用，不默认切换。
- **真机 pending（不勾选原 checkbox）**：USB 与 BT 端到端延迟 p50/p95 实测
  （`latency_probe` 回环录制）、评审目标裁决、`0x10` 弱蓝牙链路/长空闲恢复
  稳定性、BT 45k/真机 ≥10 min 漂移测量。
- **延期项**：无（延迟目标数值裁决与弱链路实测不属 0.4.0）。

### P0-04 · 统一输出调度器

- **标签**：foundation, scheduling, haptics, P0
- **关联 ADR**：ADR-0002、ADR-0003、ADR-0013、ADR-0016
- **问题**：事件到达即播、10 ms 块量化，无样本时钟/时间戳；DSP、事件合成、未来原生
  波形、扬声器与内核 FF/灯效/扳机没有统一仲裁层，最后写入者获胜。
- **范围**：
  - 共享样本时钟与可选时间戳/`due_sample` 调度；保持无时间戳事件向后兼容；
  - 来源优先级/字段所有权矩阵（触觉、扬声器、控制字段）；
  - 先“旁路观测”验证，再接管事件/DSP 混合，控制字段写入需显式启用。
- **不做**：P2 的扳机/灯效效果编排；多手柄多实例（P2-10）。
- **验收标准**：
  - [ ] 时间戳事件触发误差 ≤ 声明粒度（目标 ≤1 样本）；离线测试通过；
  - [ ] 多来源并发测试确定、可重复，无覆盖/越界；
  - [ ] 切换来源无爆音；引擎停止/关闭按规则释放资源。
- **依赖**：P0-03（延迟契约）、ADR-0003 评审通过。
- **实机验证**：并发事件 + 系统音频 + 扬声器测试，观察内核/FF 所有权行为。

#### v0.4.0 状态

- **离线部分（0.4.0；P0-04a 0.3.11、P0-04b 0.3.12 已实现）**：
  - **P0-04a（0.3.11 已实现，协议/时间线/inbox/能力协商）**：按 ADR-0016 落地
    `Event.due_sample=None` 尾部字段、旧 pickle 回落、wire 校验顺序
    `event→variant→intensity→pan→seq→due_sample` 且 `due_sample:null` 接受；
    hello/welcome 可选 capabilities、old-server 检测、scheduler off 拒绝 due
    不消耗 token；`schedule()` 冲突规则；`HapticMixer` 四阶段块顺序（同批
    `due<=start` 按 drain 顺序立即应用、未来 due 提交 timeline、二次 `take_due`、
    later/new_due 按 `(effective_due, admission_seq)` 合并、共享 2 event cap、
    clear cutoff、容量拒绝计数）；时钟原点四路径；`scheduler_enabled` 条件
    status 键；`RuntimeStatus.telemetry()` 拒绝/迟到计数。默认
    `event_scheduler_enabled=False`，旧形状/旧键保持。
  - **P0-04b（0.3.12 Wave3 已实现，输出所有权/ControlSink）**：按
    ADR-0013 落地 `ds5/control_sink.py`（`ControlClaim`/`TriggerPayload`
    原始 11B/`LightState`/`ControlSink` ABC/Memory、Bt、Hidraw sink；
    `ControlCoordinator` `off`/`observe`/`enforce`、重叠拒绝、token 不复用、
    有界重试 `release_all(max_attempts=2, retry_delay_ms=5)`/
    `release_pending`、固定快照 schema/冲突/失败脱敏、单侧 trigger
    `effect_off`、LED 组 `RELEASE_LEDS` 0x08、speaker `base_seen` 恢复、
    失败不污染）；`BridgeBackend` `control_arbiter_mode` 与
    `control_write`/`_control_overlay`/`_effective_common47()` 全路径
    （`on_hid_out` 即时 `0x31`、`stream_step`、fallback）；`observe`
    记录 app intent 与 host-side differing write（BT，不宣称精确 kernel
    归因）、USB `hidraw_advisory`/`kernel_observable=False`；`enforce`
    精确归因、只释放自有 claim、`_apply_speaker` 经内部 speaker claim；
    `stop_all`/`_close_link` 在 enforce 先释放且不发旧 trigger off，
    off/observe 保持旧 mic off + 左右 trigger off；`_cleanup_done`/
    `_finish_close` 后拒绝；`RuntimeStatus.telemetry()['control']` 与
    `Engine.control_status()/control_snapshot()` 固定 schema（17/9/六视图/
    `SCHEMA_VERSION=1` 不变）；默认 `control_arbiter_mode='off'` 零变化。
    `tests/test_control_sink*.py`、`test_control_observe_bt_app_intent.py`、
    `test_bridge_control_paths.py` 与 `test_wave3_engine_integration.py`
    （38 项）覆盖。**P0-04 离线部分至此完成（P0-04a+P0-04b）**；P2-09
    控制任务/灯效/扳机 raw payload 调度仍 Wave4 未实现。
- **验收口径修订（v0.4.0）**：原“先旁路观测，再接管事件/DSP 混合，控制字段
  写入需显式启用”落为默认 `off`、`observe`/`enforce` 均 opt-in；0.4.0 默认
  行为仍不抢占内核/游戏控制字段，旧停止 trigger-off 保留；`observe` 对 BT
  只承诺 host-side differing write 归因、USB 不观测 kernel。时间戳误差声明
  粒度为 host `SampleClock` 样本级/10 ms 块，BT 物理延迟另属真机 pending。
- **真机 pending（不勾选原 checkbox）**：并发事件 + 系统音频 + 扬声器 + 内核
  FF/灯效真实并发行为、无覆盖/越界/爆音；真实 BT 分块/延迟下 due 触发误差；
  真实设备 `observe` 冲突记录与 `enforce` 共存；停止/关闭在真实设备上的资源
  释放行为。
- **延期项**：无（多手柄多实例归 P2-10）。

## P1 · 体验还原骨架

### P1-05 · 触觉素材播放引擎

- **标签**：foundation, haptics, audio, P1
- **关联 ADR**：ADR-0001、ADR-0014、ADR-0015
- **问题**：目前只有程序化事件配方与持续层，没有任意波形素材的加载、循环、淡入淡出、
  随机变体、优先级与语音池；`HapticSynth` 固定 `MAX_VOICES=24` / 每块 2 事件上限。
- **范围**：素材格式与加载（本地/内置）、播放实例（循环点、包络、声像/强度）、
  确定性变体与种子、优先级/抢占与淡出、与事件合成/总线统一混音。
- **不做**：游戏内容包、版权素材分发（仅支持用户自有/授权素材）。
- **验收标准**：
  - [ ] 可加载并播放 48 kHz 素材（单发/循环/交叉淡化），无缝无爆音；
  - [ ] 优先级/抢占与最大语音数压力测试无崩溃/长时间阻塞；
  - [ ] 离线确定性测试与 golden 输出；性能满足 10 ms 块预算。
- **依赖**：P0-01（波形总线）、P0-04（调度/仲裁）。
- **实机验证**：真实素材经 USB 与 BT 输出对比听感，空闲省电门控仍生效。

#### v0.4.0 状态

- **离线部分（0.4.0 目标）**：按 ADR-0014 实现：
  - `ds5/wav_asset.py` 严格 RIFF/WAVE 解析（PCM16/24/32、float32、EXTENSIBLE
    GUID/valid bits/channel mask、48k stereo、truncated/chunk 边界/奇数 pad/
    重复 fmt-data/未知 chunk/尾随数据拒绝、24-bit 符号扩展、float 非有限/越界
    拒绝、`asset_*` 错误码）；
  - `ds5/haptic_assets.py` 路径安全（realpath/O_NOFOLLOW/fstat/owner/权限）、
    文件数/大小/时长/缓存字节上限、manifest schema1 ≤64 KiB fail closed、
    确定性变体、仅用户自有/授权素材（不内置版权素材，测试合成 WAV）；
  - `ds5/waveform_player.py` 实现 `WaveformSource.render_at`，由 `HapticBus`
    托管；请求字段校验、forward loop 5 ms 接缝交叉淡化、raised-cosine 包络、
    pan/intensity、priority 抢占（同优先级不抢）、**voice 上限 8（默认且硬
    上限）+ 4 preempt tails**、每块 waveform start cap 2 独立计数、drain cap
    8、缓存淘汰不影响持有引用、每块无 I/O/JSON/解码/scipy；
  - Engine API `waveform_play/stop/stop_all/status/reload_assets`、CLI
    `ds5ctl waveform list|play|stop|status`、UI 试听只调 Engine API；不扩
    wire；`asset_disabled/asset_dir_missing` 处理；
  - `tools/haptic_probe.py` 合成素材/扫频与 `--offline` 检查；
  - **默认 `haptic_waveform_enabled=False`、`waveform_bus_enabled=False`**，
    默认逐样本不变；`haptic_assets_dir=''` 不崩溃。
- **验收口径修订（v0.4.0）**：原验收第 1 条“无缝无爆音”在 0.4.0 离线由合成
  素材/确定性测试/golden 覆盖；真实素材听感与真机省电门控为真机 pending。
  语音池由最终方案定为 **8 硬上限**（v1 草稿曾考虑 16；按 10 ms 块预算与最坏
  组合 24 event+8 waveform+4 tail+8 layer 定为 8，未来实测有余量再另立调整）。
- **真机 pending（不勾选原 checkbox）**：真实素材经 USB/BT 输出对比听感、
  长跑/欠载、空闲省电门控仍生效、真实设备上的 CPU/内存/延迟表现。
- **延期项**：无。

### P1-06 · 执行器响应校准

- **标签**：foundation, haptics, hardware, P1
- **关联 ADR**：ADR-0001、ADR-0012、ADR-0014、ADR-0018
- **问题**：缺少对 DualSense/Edge 左右音圈真实频响、灵敏度、极性/相位与串扰的测量
  与补偿；同一波形在不同手柄/左右握把上表现不一致。
- **范围**：测量方法与工具（扫频/IMU/麦克风可选）、响应模型、左右通道校准、
  按型号/手柄补偿参数（固件版本记录）、与输出限幅/保护协调。
- **不做**：篡改手柄固件校准（摇杆校准属于另一模块）；无测量前不盲目套 EQ。
- **验收标准**：
  - [ ] 产出至少一台 DualSense 的实测频响与补偿前后对比数据；
  - [ ] 补偿后左右/不同设备一致性与频响平坦度达到评审阈值；
  - [ ] 校准参数可持久化、可关闭/回退；不引入削波或过热风险。
- **依赖**：P0-01（可下发任意 48k 波形）、实机硬件。
- **实机验证**：扫频 + 实际素材，左右握把盲测/IMU 测量。

#### v0.4.0 状态

- **离线部分（0.4.0 目标）**：按 ADR-0018 实现：
  - `ds5/actuator_profiles.py` schema1/存储安全（`actuator_profiles/` 0700、
    `<device_key>.json` 0600 原子写、≤256 KiB、损坏 `.corrupt` 隔离、禁 NaN/
    Inf/未知 key；原始身份不落盘；复用 ADR-0012 加盐身份 32hex 与
    `firmware_fingerprint`；`static_cache`/`synthetic`/`unknown` 不可用于精确
    匹配）；
  - 48 kHz 域系数/延迟；USB 20–1500 Hz；BT ≤2 biquad/20–1000 Hz/禁 FIR/
    禁 >1 kHz 提升/Q≤2/1.4–24 kHz 相对 1 kHz ≤ +0 dB；最大提升
    `min(config, profile, 6)-headroom`（默认有效约 3 dB）、最大衰减 24 dB；
    crosstalk 仅记录且 `compensated=true` 拒绝；
  - 多 profile 精确匹配/歧义拒绝/`profile='none'`/allow mismatch；
  - `HapticOutputStage` 输出链位置：mixer→bus→`ActuatorCompensator`→最终 limiter
    `tanh(x/0.95)*0.95`→`_write_audio` clip；仅 enabled+匹配 profile 执行，
    无匹配/禁用逐样本旁路；NaN/Inf 旁路计 `compensation_error`；状态重置/
    EventServer 无 inbox/虚拟 USB 用 BT 模型不重复补偿；
  - `tools/fit_actuator_model.py`（`--domain 48000` only，合成受控对象/外部
    WAV 拟合，安全上限与失败不改旧 profile；3k 输入明确报错，3k→48k pending）；
  - 现有摇杆校准协议/UI 不变；默认 `haptic_compensation_enabled=False`。
- **验收口径修订（v0.4.0）**：原验收第 1 条“产出至少一台 DualSense 实测频响与
  补偿前后对比数据”为**真机 pending**；0.4.0 只交付 schema/合成受控对象/外部
  WAV 拟合工具与单测，**不生成 hardware profile**、不伪造实测。原验收第 2 条
  的评审阈值待真机数据确定。
- **真机 pending（不勾选原 checkbox）**：至少一台 DualSense 实测频响/补偿前后
  对比、左右/不同设备一致性、热/削波/过热风险、真实素材听感、真实 BT 3 kHz
  链路效果与 3k→48k 转换研究。
- **延期项**：3k 录制到 48k profile 的反卷积/群延迟补偿（研究/pending）。

### P1-07 · 低延迟采集与接入

- **标签**：foundation, audio, scheduling, P1
- **关联 ADR**：ADR-0002、ADR-0007、ADR-0017
- **问题**：系统音频触觉依赖 `parec` 约 20 ms 采集 + 1024 点 STFT（约 21 ms 窗）+
  慢 AGC；官方在游戏引擎内直接拿到分轨/事件，无需回采系统输出。
- **范围**：原生 PipeWire/共享内存采集评估与实现；可选接入点（PipeWire 流元数据、
  按应用捕获、Wine/Proton/插件层）调研；与延迟补偿/时钟契约对齐；保留旧路径回退。
- **不做**：依赖特定游戏专有 SDK；不改变“不支持的应用/非 PipeWire 环境”降级能力。
- **验收标准**：
  - [ ] 建立采集端到端延迟基线并降低到评审目标；
  - [ ] 按应用/流采集可行性与 PoC 结论成文（含权限/兼容性限制）；
  - [ ] 旧路径仍可用，静音/降级行为不回退。
- **依赖**：P0-03、P0-04。
- **实机验证**：PipeWire/Pulse/纯 ALSA 环境表现，USB/BT 两条输出延迟。

#### v0.4.0 状态

- **离线部分（0.3.12 Wave3 已实现，opt-in）**：按 ADR-0017 落地
  opt-in 采集策略：
  - `ds5/audio_capture.py`（legacy/auto/pulse/pipewire；`AudioTuning`；
    `resolve_monitor_target` 优先级 `capture_sink > engine_sink > 模式默认`，
    pulse 循环去 `.monitor`、pipewire 原样；`resolve_capture_monitor_plan`
    经 `audio.resolve_monitor_plan(target, target, fn)` 统一 `AudioError`、
    默认 `audio.pulse_sink_channels`、拒绝 `.monitor`、`plan.target==target`；
    `open_pulse_monitor_policy`/`open_pure_pipewire_monitor` 失败清理、仅成功
    后设置 `capture_mode`/`target`，双声道/未知布局拒绝下混；
    `monitor_plan_for_mode`/`capture_default_sink` helper）；
  - `ds5/audio.py`：`PwSinkLayout`、`pw_list_sinks`/`pw_default_sink`/
    `pw_sink_layout`/`pw_sink_node_id`（`pw-dump` metadata
    `default.audio.sink`、Node `audio.channels`/`audio.position`）；
    `MonitorTap` `pure_pipewire` 不追加 `.monitor`，`_spawn_pwcat` 加
    `-P stream.capture.sink=true`，旧非 pure 命令/旧 argv 不变；
  - `select_backend` 只负责输出 backend 不变；`AudioBackend`
    `monitor_policy_capability`/`open_monitor_policy`；legacy 旧 `open_monitor`
    逐字不变（`PulseBackend` parec/`fallback=False`、`PipeWireBackend` 旧方法/
    `sink_channels` 仍返回 2、`AlsaBackend` 旧错误）；auto 仅一次跨模式回退；
  - Pulse open/refresh 统一 `audio.pulse_sink_channels`（不使用
    `PipeWireBackend.sink_channels` 的 2）；Engine open/refresh 同一 target
    表达式与已保存实际 `_capture_mode`（auto 回退后为 pipewire），连续 tick
    不重开；legacy/旧 fake backend 完全旧分支；`_sync_mic` 按
    legacy/pulse/pipewire/auto 解析源与 `MicBridge` policy；
  - `MicBridge` `capture_policy=legacy/auto/pulse/pipewire`、
    `source_pipewire`、pure PW 在 Pulse 输出 backend 下可达（绕过旧守卫）；
    默认 20/10 argv 与默认 pwcat 无 `--latency` 不变；
  - `audio_probe` 新增 `monitor_pipewire`（旧 `monitor` 键/文案/值不变）；
  - 本机 PipeWire 1.6.12 只读验证 `pw-dump` metadata `default.audio.sink`
    `{"name": "<node-name>"}`、Node `audio.channels`/`audio.position` 与
    2ch `pw-cat ... -P stream.capture.sink=true --target=<sink> -` 接受并产出
    原始数据；记录见 `docs/spikes/p1-07-pipewire-capture.md`（4ch/延迟/
    ALSA-Pulse 回归/真实 fixture pending）；
  - **默认 `audio_capture_backend='legacy'`**，旧路径逐字不变。
- **验收口径修订（v0.4.0）**：原验收第 2 条“按应用/流采集可行性与 PoC 结论
  成文”在 0.4.0 仅作为 **spike**（`docs/spikes/p1-07-pipewire-capture.md`
  研究记录与 PoC 门禁，未实现按应用/Wine，不纳入功能完成）；纯 PW 为
  opt-in，`legacy` 默认与旧路径不变；4 声道真实 DualSense 与端到端延迟需
  真机。
- **真机 pending（不勾选原 checkbox）**：真实 PipeWire 采集（含 DualSense 4ch
  sink、非 DualSense 2ch、layout 未知拒绝下混）、采集端到端延迟基线与评审
  目标、USB/BT 两条输出延迟、ALSA/纯 Pulse 回归、真实 `pw-dump` fixture
  跨版本、4ch `pw-cat` 接受性确认。
- **延期项**：按应用/流采集（PipeWire 流元数据、Wine/Proton/插件层）仅
  研究记录（`docs/spikes/p1-07-pipewire-capture.md`），未实现，可行性/权限/
  兼容性 PoC 仍 pending，不纳入 0.4.0 功能完成；未来 libpipewire 另立 ADR。

### P1-08 · 扬声器 × 触觉同步

- **标签**：foundation, audio, haptics, P1
- **关联 ADR**：ADR-0001、ADR-0003、ADR-0014、ADR-0015
- **问题**：目前蓝牙扬声器走 48k→45k 线性重采样 + 固定 160 kbps Opus，USB 走系统
  输出；扬声器、触觉、事件之间没有样本级同步、延迟匹配与统一混音总线。
- **范围**：扬声器/触觉共享样本时钟与统一混音总线；延迟匹配与补偿；音量/静音协调；
  为“同一事件的声音+触觉”提供同步调度接口；评估 Opus/重采样质量基线。
- **不做**：3D 音频引擎/游戏音效重实现；本轮不强制替换 Opus 编码器。
- **验收标准**：
  - [ ] 同一事件的扬声器与触觉输出延迟差 ≤ 评审阈值（有测量数据）；
  - [ ] 扬声器/触觉混音测试覆盖静音、模式切换、空闲门控，无爆音/截断；
  - [ ] 不影响现有麦克风/扬声器控制与系统输出行为。
- **依赖**：P0-04（调度/时钟）、P0-01（波形总线）。
- **实机验证**：蓝牙/USB 录制扬声器与触觉同步脉冲，测偏差与听感。

#### v0.4.0 状态

- **离线部分（0.4.0 目标）**：按 ADR-0014 实现：
  - `ds5/speaker_sync.py`：`DelayRing`（最大 200 ms 正向延迟）、`SpeakerCueLane`
    （`enqueue/start_sample/render_at/set_enabled/reset`，有界总容量 480000 帧、
    单条 2 s、命令队列 64、块首 drain ≤4、锁序单向、错误码 `speaker_cue_*`）；
  - Engine `_write_audio` ch0/1 加性 cue（不替换系统音频）、Engine cue API
    （`schedule_speaker_cue/cancel_speaker_cue/clear_speaker_cues/
    speaker_cue_status`，token 不复用、cancel queued/playing 语义）；
  - `HapticDelayRing` 作为 `HapticOutputStage` 末尾可选延迟（target=haptic）；
  - 真值表 `speaker_cue_enabled` × `speaker_sync_enabled` 四组合、
    `speaker_sync_target=auto/speaker/haptic`、`speaker_cue_delay_ms` 0..200/
    clamp、`sync_side`/`sync_noop_no_cue` 一致；
  - 模式边界 5 ms fade-out 清 cue/ring（关闭/speaker_enabled/sink mute/hold/
    HAPTICS↔IDLE/音频重开）、回 FULL 淡入丢弃迟到；`SpeakerReservoir` 不变；
  - 45k/Opus 离线 `speaker_timebase` 模型（48k/45k reservoir/Opus 包率/
    lookahead/10.667 ms）；`SpeakerReservoir`/Opus 未改；
  - 默认 `speaker_cue_enabled=False`、`speaker_sync_enabled=False`，ch0/1 恒零
    且不调用 lane，逐字节回归。
- **验收口径修订（v0.4.0）**：离线完成范围限定为 **cue lane + haptic delay
  ring + 离线 timebase 模型**；原验收“同一事件扬声器与触觉延迟差 ≤ 评审阈值
  （有测量数据）”中的**系统音频（PipeWire 系统输出）与触觉端到端同步、真机
  延迟阈值、45k/Opus 校准待真机 pending**；`target=speaker` 只能延迟本应用
  cue，不能延迟外部系统音频；`target=auto` 基于离线模型选侧，USB 系统输出
  真实延迟未知（真机后填）。
- **真机 pending（不勾选原 checkbox）**：BT/USB 录制扬声器与触觉同步脉冲、
  系统音频同步偏差/评审阈值、45k/Opus 真机校准与长漂移、真实模式切换/空闲
  恢复无爆破音/截断、听感。
- **延期项**：无（Opus 替换不在范围）。

## P2 · 官方功能完整度

### P2-09 · 自适应扳机与灯效引擎

- **标签**：foundation, controls, P2
- **关联 ADR**：ADR-0003、ADR-0013
- **问题**：`ds5/triggers.py` 仅 `effect_off()`；灯条/玩家灯/静音灯/亮度字段虽在
  `hidproto` 中定义但无创作/调度层；官方游戏将扳机、灯效与触觉/声音一起编排。
- **范围**：扳机效果编码/创作 API（反馈/阻力/武器/弓/振动等）与过渡编排；灯效
  （灯条/玩家灯/静音灯/亮度）控制；与内核 `hid-playstation`/游戏 FF 的输出所有权
  仲裁（默认不抢写，显式启用）；离线字节级/golden 测试。
- **不做**：修改手柄固件；无仲裁的并发写入。
- **验收标准**：
  - [ ] 字节级输出校验与常见效果模式覆盖；测试覆盖与内核/FF 冲突场景；
  - [ ] 用户未启用时不影响游戏/内核的扳机与灯效；
  - [ ] 任务/过渡可取消、释放时恢复安全状态。
- **依赖**：P0-04 / ADR-0003 仲裁层。
- **实机验证**：真实手柄上验证拉弓/阻力/振动/灯效与游戏原生效果共存。

#### v0.4.0 状态

- **离线部分（0.4.0 目标）**：按 ADR-0013 实现：
  - 逐字段所有权矩阵与 `ControlSink`/`ControlCoordinator`（BT
    `BtControlSink` 经 `BridgeBackend.control_write`；USB
    `HidrawControlSink` `hidraw_advisory`）；`control_arbiter_mode=off/observe/
    enforce`（默认 off）；BT `common47` base + `_control_overlay`/
    `_effective_common47()` 全路径；observe app intent/ObservedLink 与
    host-side differing write；enforce 精确区分与只释放自有 claim；
  - `LightState`/valid flags/`VALID_FLAG1_RELEASE_LEDS` 释放（不归零 RGB/
    亮度）；trigger left/right 独立 claim，释放只对 owned side 发 `effect_off()`
    + 对应 flag；speaker 等字段 `base_seen` 恢复；mic/power/UAC/seq 所有权不
    迁入；
  - `TriggerPayload` 仅原始 11 字节长度/范围校验；**唯一内置效果
    `triggers.effect_off() = [0x05]+10×0`**；未核实模式无命名 API；
  - `ControlTaskScheduler` 20 ms host tick、任务开始/结束/取消/释放栈、取消
    幂等、仅经 ControlSink；不扩外部 wire；进程异常退出无看门狗（依赖 OS 关闭
    句柄与既有清理），有界释放重试与 `ControlCoordinator.snapshot()` 固定
    schema；
  - **默认旧 trigger-off 保留**（`control_arbiter_mode='off'` 时
    `Engine._apply_triggers_off()`/`_close_link()` 与
    `BridgeBackend.stop_all()` 旧 mic off+左右 trigger off 逐字节不变）。
- **验收口径修订（v0.4.0）**：原验收“常见效果模式覆盖”**不在 0.4.0 完成**：
  feedback/resistance/weapon/bow/vibration 等模式布局/过渡字节未核实，禁止
  猜测/编造；仅提供 `effect_off()` 与调用方原始 11 字节 payload，该 checkbox
  保持 `[ ]`。原“用户未启用时不影响游戏/内核”修订为：默认运行期不新增抢写，
  停止时保留 v0.3.8 旧 trigger-off 清理；显式启用 arbiter 后只释放本应用 claim
  的字段，不发全局 off。任务/过渡取消与安全释放按第 2 条离线架构测试覆盖。
- **真机 pending（不勾选原 checkbox）**：真实手柄验证拉弓/阻力/振动/灯效与
  游戏原生效果共存；真实模式字节 capture；内核/FF 冲突与释放后游戏/内核状态
  不被误清；异常退出/断连恢复行为。
- **延期项**：未核实扳机效果模式/命名 API（需可验证协议资料后另立 ADR）；
  外部 wire/TCP 控制接口。

### P2-10 · 多手柄与能力模型

- **标签**：foundation, architecture, P2
- **关联 ADR**：ADR-0003、ADR-0012、ADR-0018
- **问题**：`Engine` 当前是单手柄假设；官方是系统级多手柄/多用户；也缺少统一的
  设备能力描述（USB/BT、是否有 haptic 通道、声道映射、固件能力、Edge 特性）。
- **范围**：按设备实例的引擎/桥接会话模型；设备能力探测与描述；按控制器 Profile
  （配置/校准/历史隔离）；多实例资源与锁管理；事件/输出路由。
- **不做**：跨网络/远程手柄；本轮不做多用户系统服务化重构（可另立后续）。
- **验收标准**：
  - [ ] 两台控制器可同时连接并独立输出触觉/音频（USB/BT 混合场景实测）；
  - [ ] 设备能力表覆盖 DualSense/Edge 与 USB/BT；缺少能力时正确降级；
  - [ ] 现有单手柄 API/配置/CLI 兼容，单实例路径无回归。
- **依赖**：P0-04、ADR-0003、现有单手柄地基稳定。

#### v0.4.0 状态

- **离线部分（0.4.0 目标，仅 Stage A；0.3.11 离线实现已完成）**：已按
  ADR-0012 落地身份/能力表/固件快照/条件 RuntimeStatus 发布：
  - `ds5/device_identity.py`：加盐 HMAC-SHA256 身份键（32 hex）、32 字节盐/
    目录 0700/文件 0600、损坏 `.corrupt` 新建；USB serial/sysfs `uniq`、BT MAC、虚拟
    桥接映射；原始 serial/MAC 不进入文件名/JSON/日志/RuntimeStatus；
    `BridgeIdentity` 不可变快照（`source/device_key/model/transport/
    link_kind/virtual_busid/virtual_serial_present/firmware_fingerprint`）；
  - `ds5/capabilities.py`：`DeviceCapabilities` 双型号（DualSense 0x0CE6 /
    Edge 0x0DF2）× usb_wired/bt_hid/bt_bridge_virtual_usb/unknown 能力表；
    unknown 降级；已采集元数据 + 缓存固件快照；
  - `FirmwareSnapshot.source`（`usb_live_0x20/bridge_live_0x20/
    bridge_local_0x20/static_cache/synthetic/unknown`）与
    `usable_for_profile` 映射；PadLink 仅 `virtual=False` 读取 0x20；
    `feature_cache.json` 静态缓存/合成零数据不可用于 profile；
  - RuntimeStatus 只读发布（`RuntimeSources.capabilities`；默认关闭不新增
    key，开启时条件字段固定集合；不 I/O、不加锁、不泄露原始身份）；
  - 身份可在 `haptic_compensation_enabled=True` 时供 P1-06 使用（不依赖
    capabilities 开关）；Stage B/C 文件级改造清单与双假设备测试矩阵见
    ADR-0012 第 2.3 节。
- **延期项（明确延期 v0.5.x）**：
  - **Stage B**：按设备 profile/校准隔离、设备选择器；
  - **Stage C**：多 Engine/每设备锁、Bridge busid/port、EventServer 端口、
    音频卡身份匹配、AudioRouting primary、双假设备测试（双假设备测试矩阵仅
    文档化，不在 0.4.0 执行）。
- **真机 pending（不勾选原 checkbox）**：两台真实控制器（DualSense/Edge、
  USB/BT 混合）同时连接并独立输出触觉/音频；真实 0x20 固件读取/断连重连/
  指纹变化；真机能力表覆盖与降级确认。
- **验收口径修订（v0.4.0）**：P2-10 在 0.4.0 **只交付 Stage A**，不宣称支持
  多手柄同时运行；原验收第 1 条“两台控制器同时连接并独立输出”保持真机
  pending，Stage B/C 落地后由真机回归关闭。单手柄 API/配置/CLI 兼容与默认
  路径无回归由离线回归测试覆盖。

## 通用完成定义（DoD）

每个 Issue 合并前必须满足：

- [ ] 有对应 ADR/设计记录（需要时）与可测量的验收结果；
- [ ] 离线单元测试覆盖新增逻辑与失败路径，完整测试套件通过；
- [ ] 默认路径可回退，未破坏既有协议/配置/CLI；
- [ ] 涉及硬件/传输的项在真机回归清单中有明确记录；
- [ ] `tools/baseline_measure.py` 前后对比数据附在 PR/提交说明中。

> v0.4.0 口径补充：以上 DoD 中“可测量的验收结果”与“真机回归清单有明确记录”
> 在 0.4.0 只表示离线结果与真机 pending 清单已记录；涉及硬件的 Issue 完成
> 定义仍需真机 checkbox 全部关闭后才能视为完成。v0.4.0 = offline foundation +
> opt-in，不是 issue-complete。
