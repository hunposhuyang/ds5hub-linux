# ADR-0005: 蓝牙音频/触觉流边界与所有权

- 状态：Proposed
- 日期：2026-12-23
- 关联路线图：P0-01 全带宽触觉波形直通、P0-02 高品质蓝牙降采样链、P0-03 低延迟与缓冲工程、P0-04 统一输出调度器
- 决策者：待评审

## 背景与问题

改造前 0x32/0x36 蓝牙流的状态和规则分散在 `ds5/bridge.py`（约 20 个字段、
`on_iso_out`、`_stream_loop`、`_write_bt_locked`）、`ds5/btcodec.py`
（`SpeakerReservoir`、`HapticDownsampler`）与 `ds5/hidproto.py`（旧
`StreamReport` 内部维护 `audio_seq`/`seq`）。
`HAPTIC_SILENCE_LEVEL=255` 硬编码了旧 `HapticDownsampler` 的 `/3840` 截断公式；
旧测试依赖 `_stream_mode`、`_audio_active_until` 等私有字段；ADR-0004 还计划替换
downsampler。已知问题 #11、#12 与 0x32 写阻塞期间的并发边界需要显式记录。

## 决策

引入深 module `BtStreamPipeline` 收拢蓝牙流的策略与状态，并明确所有权、锁与迁移顺序。

### 所有权

- `BridgeBackend` 保留 transport 层：4-bit 包 `seq`（0x31、mic 控制 0x32、haptics-only
  0x32、0x36 共用线序）、`ioctl_lock`、`bt.write_report`、`debug.record_output`/
  `record_output_error`、`common47`、`mic_enabled`、0x31 发送、mic 控制 0x32、RX、UAC
  音频控制值与 `audio_lock`、线程与生命周期（start/stop/close/reaper）。
- `BtStreamPipeline` 拥有流策略层：8-bit `audio_seq`、静音门控阈值（haptic 原始峰值
  255、speaker 后增益峰值 2）、`FULL/HAPTICS/IDLE` 模式与保持窗口、首块强制 active、
  `opus_pending`/`haptic_pending` 队列与 drop-oldest、节拍计划、codec 编排
  （`SpeakerReservoir`/`HapticDownsampler`）、`_haptics_only_available` 降级标志与
  0x32 回退决策、流计数与 stream 指标。
- `ds5/hidproto.py` 流报告构建改为纯函数：`stream_report`（0x36，398 B）与
  `haptics_only_report`（0x32，142 B），按各自报文显式接收 `seq`/`audio_seq`/
  `common47`/`mic`/`latency` 与 `haptics64`/`opus200` 载荷；生产路径不再维护
  内部计数器，测试与工具同步迁移。
- 静音门控阈值属于 pipeline 策略，不属于 codec interface；codec 只保留
  `feed`/`reset`/`close`。speaker 门控比较乘过 UAC 增益后的峰值，haptic 门控比较
  原始峰值；`SpeakerReservoir` 不参与门控。
- 后端每块向 pipeline 提供一次 speaker gain 快照；保持现有 `_speaker_gain` 行为
  （每块一次；是否改为单次原子读取另行决定）。

### 锁与发送事务

- 锁层级：`_mic_toggle_lock -> ioctl_lock -> backend.lock -> pipeline.lock`；
  `audio_lock` 只做短的音频控制快照，不跨越蓝牙写或 pipeline 状态锁；现有
  `_mic_control_lock`/`_lifecycle_lock` 不改变其生命周期边界。
- `ioctl_lock` 不跨越 sleep 或 codec feed，但覆盖“写前刷新 → `seq`/`audio_seq`
  分配 → 0x32 写入 → 回退决策与序号重分配 → 0x36 写入”的完整临界区；两次写入共享
  第一次的 `common`/`mic` 快照。
- `backend.lock` / `pipeline.lock` 不跨越蓝牙写入；codec 编码在 pipeline 状态锁外；
  设计中的 `finalize` 在实现中为 `prepare_write`，只比较已存储的 mode/generation，
  不按 `now` 重新做窗口过期。
- 发送采用 `reserve`/`prepare_write` 两阶段（对应设计稿的 `reserve`/`finalize`），
  保留“sleep 前取包、drop-oldest、写前刷新与陈旧包转换”的现有语义；`render` 生成
  线报文并推进 8-bit `audio_seq`，`on_write_failure` 仅处理 0x32 写失败回退；
  pipeline 只接收 `now` 参数，不调用 sleep/Condition；driver 线程与节拍等待留在
  backend。
- 写结果由 backend 以显式结果（`ok`/`short`/`error`）返回；pipeline 决定回退并产出
  0x36 规格，backend 在同一 `ioctl_lock` 事务内执行。0x32 与 mic 控制 0x32 使用显式
  类型区分，不按报文内容猜测。错误计数、短写判定与 `debug` 记录保持现有语义。

### 行为保持与迁移

- 本次为纯结构重构，默认行为逐字节/逐计数不变；#11（0x32 回退时 `audio_seq` 与
  4-bit `seq` 双递增）、#12（0x32 失败后永久降级）、#13（0x32 写阻塞期间模式切
  IDLE 的竞态）作为 known-current characterization 保留，不在本次修复。
- 动代码前先加最小可测 hook（clock/stream driver），用 fake clock、fake codec/writer
  冻结 golden，覆盖 silent first block、`FULL→IDLE`、`FULL→HAPTICS→FULL`、窗口过期、
  0x32 回退（含 #11/#12/#13）、mic 控制与 0x36 交错、`common47` 更新、`audio_seq`/
  `seq` 回绕、空队列/idle 不消耗序号、`next_at` 重对齐、latency 字节、错误与 stop、
  `debug.record_output`/`record_output_error` 顺序与 source、计数精确增长、
  HAPTICS↔FULL 时 `haptic_pending` 保留而 `opus_pending` 丢弃、`opus_discarded`、
  首块空帧不触发、close/reaper 与 `stop_all` 清理。
- `tools/baseline_measure.py` 增加确定性 `stream` 段并记录 `opus_version()`；真实
  Opus 与 fake codec 分层验证，golden 复用同一 encoder 实例（`reset` 不清 Opus 状态）。
- 迁移顺序：
  0. 前置可测性改造（行为不变）+ 冻结 golden 与 `stream` 基线；
  1. `hidproto` 的 stream builder 纯函数化，同步迁移 tests/tools；
  2. 一次性抽出 `BtStreamPipeline`（mode/窗口/队列/codec/`audio_seq`/降级标志一起搬）；
  3. 迁移 tests/tools 到公开 interface，保留真实线程的线序/并发集成测试；
  4. 更新文档与 ADR。

## 实现状态与迁移结果

- 迁移第 0–3 步已完成，第 4 步随本版本文档同步完成：`BtStreamPipeline` 位于
  `ds5/btstream.py`，`BridgeBackend` 保留 transport 层，`stream_step()` 提供不依赖
  线程的确定性单步驱动；流报告纯函数在 `ds5/hidproto.py`；测试与工具已迁移到公开
  interface，保留真实线程的线序/并发集成测试。
- 公开 interface：`observe_block`/`reserve`/`prepare_write`/`render`/
  `on_write_failure`/`record_send`/`record_stream_error`/`record_iso_out_error`/
  `record_iso_out_drop`/`record_bt_write_error`/`clear`/`metrics`/`snapshot`/
  `close`。`restore()`/`enqueue_opus()`/`enqueue_haptic()` 是确定性测试/工具
  seam，生产路径不使用；生产入队由 `observe_block` 驱动 codec 完成。
- 验证：新增确定性蓝牙流 golden 23 项（`tests/test_bt_stream_golden.py`）、
  pipeline 公开接口测试（`tests/test_btstream.py`）与真实 Opus encoder 复用测试
  （`tests/test_btcodec.py`）；完整测试 1151 项通过、4 项跳过。
- 基线：`tools/baseline_measure.py --section stream` 使用 fake clock/codec/writer
  驱动 `FULL`/`HAPTICS`/`IDLE` 场景，输出确定性 `reports`（0x36 398 B、0x32
  142 B）、`mode_transitions`（`idle->full->haptics->idle`）、`queue_counts`、
  `codecs`、`counters` 与 `opus_version`（本机记录为 `libopus 1.6.1`）；仅
  `info.wall_time_ms` 为信息字段，不参与对比。
- #11/#12/#13 行为由 golden 锁定，仍为 known-current，未在本轮修复；ADR 状态保持
  Proposed，等待评审。

## 勘误/更新（0.3.6，见 ADR-0009）

- 本 ADR 中“`BridgeBackend` 保留 transport 层……UAC 音频控制值与 `audio_lock`”及
  “`audio_lock` 只做短的音频控制快照”的所有权描述已有后续结论：0.3.6 起 UAC 音频
  控制值与状态锁迁至 backend 持有的 `UacControlState`（`ds5/usbip/uac.py`/
  `ports.py`），`BridgeBackend` 不再维护 `audio_values`/`audio_lock`；Base UAC 钩子
  保持 no-op/`None`，不引入版本、监听器或事件总线。详见
  [ADR-0009](0009-usbip-backend-ports-uac-ownership.md)。
- “是否改为单次原子读取另行决定”已有结论：0.3.6 起 speaker/mic gain 通过
  `UacControlState.read_mute_volume()` 在单次状态锁内读取 mute+volume，消除两次锁
  之间的撕裂读；backend 替换/生命周期与 duck `on_iso_out` 收敛也在 ADR-0009 记录。
- 除上述所有权与增益读取更新外，本 ADR 其余历史结论（蓝牙流所有权、锁层级与
  #11/#12/#13 未修复）保持不变。

## 候选方案（未采用）

- 保留 `BridgeBackend` 现状只加一层转发：interface 不变窄，复杂度仍在原处。
- 先抽“不含 codec/report 的纯策略 pipeline”：队列、`audio_seq`、降级标志归属未搬，
  会产生两套状态与接口返工。
- 由 codec 声明“输入活动/输出全零”分类：切换 downsampler 会改变静音门控/0x32 省电
  逻辑，与 ADR-0004 冲突；dither 也使“零输入输出全零”不稳定。
- 写前才弹队列的一阶段 API：会改变 drop-oldest 与陈旧包转换的可见语义，需单独决策。

## 验收标准

- [ ] golden 行为等价场景通过，且 #11/#12/#13 known-current 行为与 golden 一致。
- [ ] 所有权与锁契约有测试覆盖：并发 mic 控制/0x31/stream 线序、短写、错误计数、
  `debug` 记录、`stop` 语义、`stop_all`/`close`/reaper。
- [ ] tests/tools 通过公开 interface 操作流状态，不依赖流私有字段；保留真实线程集成测试。
- [ ] 完整测试套件、`tools/baseline_measure.py` 与 `tools/ds5_benchmark.py` 通过。
- [ ] ADR-0004、`docs/roadmap-issues.md` 与 `docs/adr/README.md` 已同步。
- [ ] #11/#12/#13 在新 ADR/实现说明中关联，且未被本次重构意外修复。

## 不做范围

- 修复 #11/#12/#13。
- 实现 ADR-0002 的样本时钟/`due_sample`、ADR-0003 的输出仲裁、ADR-0001 的波形直通通道。
  - 补充（0.3.2）：宿主 48 kHz 内部 `SampleClock`/`Timeline` 已在候选 2 实现（见
    ADR-0002「实现状态（0.3.2，部分）」）；蓝牙流仍保持墙钟语义，跨时基映射留给
    P0-03/P0-04。
- 修改蓝牙 HID 报文布局、CRC、包频、固件或 USB 路径。

## 风险与未验证项

- 回退事务与锁层级复杂，需并发测试才能真正证明无死锁/错序。
- 流报告纯函数化（`stream_report`/`haptics_only_report`）牵动多个测试与
  `tools/ds5_benchmark.py`，迁移范围较大；已完成迁移。
- golden 受 libopus 版本/浮点差异影响，需记录版本并区分 fake codec 与真实编码层。
- #13 竞态在纯重构中保留，需显式标注避免被误认为已修复。

## 参考

- `ds5/bridge.py`、`ds5/btstream.py`、`ds5/btcodec.py`、`ds5/hidproto.py`、
  `ds5/btmic.py`
- `tests/test_bt_stream_golden.py`、`tests/test_btstream.py`、`tests/test_btcodec.py`、
  `tests/test_baseline_measure.py`
- `tests/test_bridge.py`、`tests/test_hidproto.py`、`tests/test_latency_scenarios.py`、
  `tests/test_performance_boundaries.py`、`tests/test_behavior_boundaries.py`
- `tools/baseline_measure.py`、`tools/ds5_benchmark.py`
- `docs/adr/0001-haptic-waveform-bus.md` ~ `docs/adr/0004-bt-downsample-quantization.md`
- GitHub issues #11、#12、#13

## 勘误/更新（0.3.9，见 ADR-0015）

- **`HAPTIC_SILENCE_LEVEL` 策略归属**：静音门控阈值不再硬编码为 codec/类常量
  依赖；`BtStreamPipeline` 通过策略构造参数 `bt_haptic_silence_level`（默认
  255）持有，保留 `HAPTIC_SILENCE_LEVEL = 255` 类属性与构造参数
  `haptic_silence_level` 默认 255 以兼容旧测试；quality codec 不提供
  `input_active/output_all_zero`，门控仍只按输入原始峰值判活；quality 初始
  阈值也是 255，不凭无实测改阈值。
- **direct 16:1**：quality downsampler 不保留 45k reservoir，直接 48k→3k
  16:1；包数/节拍/64 B 对齐与旧实现一致，详见
  [ADR-0015](0015-quality-bt-downsampler-latency-telemetry-config.md)（默认仍
  legacy）。
- **close 所有权**：`QualityHapticDownsampler.close()` 幂等并释放缓冲，由
  `BtStreamPipeline.close` 通过既有 `getattr(codec, 'close')` 调用，所有权同
  `SpeakerReservoir`；closed 后 `feed`/`flush` 抛 `RuntimeError`、`reset`
  no-op。
- 本 ADR 的蓝牙流所有权、锁层级、发送事务与 **#11/#12/#13 known-current 未
  修复**结论保持不变；真机 A/B/长跑验证 pending。

## 勘误/更新（修复 #11/#12/#13，2026-12-26）

- **#11（回退序号跳号）**：0x32 失败尝试与 0x36 回退共享同一组 4-bit `seq`
  与 8-bit `audio_seq`，一次发送尝试只推进一次；`render` 对已携带 `audio_seq`
  的回退 plan 不再重复推进；陈旧失败丢弃计划时释放本次已分配的 `seq`/
  `audio_seq`，后续报文无跳号。
- **#12（永久降级）**：0x32 写失败仍立即降级并回退 0x36，但降级状态带确定性
  指数退避（初始 5 s、上限 60 s，对齐桥接生命周期退避区间）自动重试探；退避
  到期在下一 ISO OUT 块重新启用，只有新的仅触觉活动才再次发送 0x32，成功恢复
  后重置退避。降级原因/最近失败时间/重试时间/恢复时间与次数进入 pipeline
  指标、`BridgeBackend.debug_metrics()` 与日志。
- **#13（写阻塞竞态）**：`StreamSendPlan` 携带 generation；`on_write_failure`
  在 pipeline 锁内比较当前 mode/generation。若写阻塞期间已切 IDLE 或
  generation 已变化，只记录失败/降级并丢弃陈旧计划，不强制 FULL、不写 0x36、
  不发送旧触觉包；若当前已切换为 HAPTICS 则切到 FULL 以保持模式不变量。正常
  同 generation 失败仍按原语义回退。失败决策完成后的 0x36 回退写若被模式切换
  阻塞，与普通 0x36 写共享同类固有竞态，不在本次额外改变范围内。
- 原 golden 中 #11/#12/#13 的 known-current 特征测试已改为修复回归测试，并
  增加 HAPTICS→FULL 阻塞切换与退避/恢复日志断言；历史结论不改写。ADR 状态
  保持 Proposed；真机 A/B/长跑验证 pending。
