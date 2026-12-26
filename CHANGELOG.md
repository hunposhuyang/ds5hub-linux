# Changelog

本项目版本号遵循 [Semantic Versioning](https://semver.org/lang/zh-CN/)，变更记录按版本倒序排列。

## [0.5.1] - 2026-12-26

> 发布 v0.5.0 之后的修复：蓝牙流 0x32 回退/降级恢复与写阻塞竞态修复；调试页
> 移除摇杆圆盘与轨迹图，仅保留并完整显示摇杆读数。

### 修复（Fixed）

- 蓝牙流 0x32 仅触觉回退序号跳号（#11）：0x32 失败尝试与 0x36 回退复用同一
  4-bit `seq` 与 8-bit `audio_seq`，陈旧计划丢弃时释放已分配序号。
- 0x32 失败后进程内永久降级（#12）：降级后按 5 s 起倍增、上限 60 s 的指数
  退避自动重试探 0x32，成功恢复后重置退避；降级原因、失败/重试/恢复时间与
  次数进入 pipeline 指标、`BridgeBackend.debug_metrics()` 与日志。
- 0x32 写阻塞期间模式切换竞态（#13）：失败回退前校验 plan generation 与当前
  模式，已切 IDLE 或 generation 变化时丢弃陈旧计划，不强制 FULL、不写出旧
  触觉包；正常失败回退行为保持不变。

### 变更（Changed）

- 调试页移除摇杆圆盘与轨迹图及对应绘制/轨迹状态，仅保留「摇杆读数」；
  读数不再被 40 字符截断，完整显示左右摇杆归一化值与原始值，断开连接时清空。

### 验证（Verification）

- 本地 Python 3.14（`.venv`）：全量 unittest **2567 tests OK（skipped=12）**；
  `python3 -m compileall -q ui ds5` 通过；真实 GTK 渲染验证调试页读数完整显示。
- 由本版本 Ubuntu 22.04 / Python 3.10 Release workflow 验证并发布。

## [0.5.0] - 2026-12-26

> 功能精简（破坏性变更）：移除手柄摇杆校准与微调（中心/外圈校准、12 项微调、
> 校准记录与保存）及其界面和后端；调试页面其余功能、触觉与执行器响应校准等
> 保持不变。

### 移除（Removed）

- UI：删除 `ui/calibration_window.py`、`ui/calibration_presenter.py`、
  `ui/calibration_runtime.py`；`ui/app.py` 移除校准窗口跟踪与关闭清理；
  `ui/debug_page.py` 移除「摇杆校准与微调」分组、校准可用性状态与
  「打开校准与微调」入口，其余调试功能不变。
- 后端：删除 `ds5/calibrate.py`、`ds5/calibration_workflow.py`；
  `ds5/engine.py` 移除校准会话/校准 hold 与 `calibration_availability()`、
  `create_calibration_session()`、`release_calibration_session()`；
  `ds5/runtime_status.py` 移除 `calibration()` 投影、`debug()` 快照的
  `calibration` 键及不再使用的 `RuntimeSources.bridge_running` 来源；
  `ds5/render_session.py` 移除 `calibration_hold_provider`；
  `ds5/capabilities.py` 移除 `calibration_supported` 字段。
- 测试与文档：删除 4 个校准测试文件并清理相关用例；同步 README、GLOSSARY、
  THIRD_PARTY_NOTICES、ADR-0008 状态与路线图说明，移除
  `LICENSES/dualshock-tools-MIT.txt`。

### 验证（Verification）

- 本地 Python 3.14：全量 unittest **2564 tests OK（skipped=3）**；
  `python3 -m compileall -q ui ds5` 通过；代码审查与独立验收通过。
- 由本版本 Ubuntu 22.04 / Python 3.10 Release workflow 验证并发布。

## [0.4.3] - 2026-12-26

> 修复 v0.4.2 发布 CI 在 Ubuntu 22.04 / Python 3.10 上剩余的遥测分配断言误报；
> 运行时行为、架构深化内容与 v0.4.1 相同。

### 修复（Fixed）

- `tests/test_latency_telemetry.py`：精确过滤
  `*/ds5/latency_telemetry.py`（不再误匹配测试文件），并预热 CPython 3.10
  调用帧/trace 缓存后比较稳态分配；仍验证禁用 `record_*` 不读时钟、不分配
  遥测环/容器，Python 3.10/3.12/3.14 定向测试均通过。

### 验证（Verification）

- 本地 Python 3.10.22、3.12.13、3.14.10 定向 `tests.test_latency_telemetry`
  22 项通过；Python 3.14 全量 unittest **2686 tests OK（skipped=11）**。
- 由本版本 Ubuntu 22.04 / Python 3.10 Release workflow 验证并发布。

## [0.4.2] - 2026-12-26

> 修复 v0.4.1 Release 构建在 Ubuntu 22.04 / Python 3.10 上暴露的测试兼容性
> 问题；运行时行为、架构深化内容与 v0.4.1 相同。

### 修复（Fixed）

- `tests/test_latency_telemetry.py`：禁用遥测零分配断言改为按
  `tracemalloc` 文件过滤只统计 `ds5/latency_telemetry.py` 内分配，并释放循环
  变量，避免 Python 3.10/3.12 解释器调用开销与后台线程噪声造成发布 CI 误报；
  仍验证 `record_*` 不读取时钟、不分配遥测环/容器。

### 验证（Verification）

- 本地 Python 3.12 定向 `tests.test_latency_telemetry` 22 项通过；Python 3.14
  全量 unittest **2686 tests OK（skipped=11）**。
- 由本版本 Ubuntu 22.04 / Python 3.10 Release workflow 验证并发布。

## [0.4.1] - 2026-12-26

> 架构深化重构与稳定性修复发布：不新增用户功能、配置默认值、wire 或依赖；
> 默认关闭路径保持逐样本/逐字节兼容。9 个深 module 拆分与多轮评审修复落地；
> 真机同步/听感/硬件条目仍为 `pending_hardware`，不宣称硬件达标。

### 变更（Changed）

- 架构深化（9 个候选落地；`ds5/engine.py` 6373 → 约 3576 行，保留薄委托与
  兼容代理）：
  - `ds5/render_session.py`：RenderSession 收拢音频 generation token、块渲染/
    写入、暂停淡出、统一 cleanup ledger 与延迟清理；移除 `__module__` 探测。
  - `ds5/speaker_stream.py`：SpeakerStreamCoordinator 统一流模式、cue wake/
    授权、暂停淡出与 12 字段 `speaker_cue_status`；块首模式快照与实时模式通过
    `reconcile_live` 协调。
  - `ds5/timebase.py`：TimebaseAuthority 单源时基常量、SyncPlan 真值表、延迟
    钳制、不可变 TimebaseSnapshot 与 provenance。
  - `ds5/monitor_session.py`：MonitorSession 拥有监听 tap 会话、目标/声道、
    重试节流、stale 清理与错误状态；删除 `capture_default_sink` 转调壳。
  - `ds5/bridge_lifecycle.py`：BridgeLifecycle 拥有桥接发现/构造/重试退避/
    lease/清理与固定 9 键只读观察端口。
  - `ds5/waveform_runtime.py`：WaveformRuntime 拥有每代 HapticBus/
    WaveformPlayer/HapticAssetLibrary、挂载不变量、配置对账与暂停渲染；
    控制锁与热路径状态锁分离，暂停状态由音频线程应用。
  - `ds5/synth_preparation.py`：SynthPreparation/PreparedSynth 把 SciPy/
    recipe/filter 准备移出音频热路径，移除全局 `_PREWARMED_RATES`。
  - `ds5/compensation_controller.py` + `ds5/actuator_limits.py`：
    CompensationController 收拢补偿配置/limits/profile/安装替换/8 字段状态；
    limits 收敛为单源。
  - `ds5/control_session.py`：ControlSession 收拢协调器切换、speaker claim
    迁移、observe 意图、ControlTaskScheduler 绑定、释放顺序与固定快照。
- 文档：`GLOSSARY.md` 新增新模块/概念词条；`docs/adr/0017-...` 与
  `docs/roadmap-issues.md` 补充 `capture_default_sink` 删除勘误；移除已取消的
  v0.5+ 架构主线规划文档（ADR-0019/PRD/路线图）及其索引引用。

### 修复（Fixed）

- 蓝牙新提示音唤醒 FULL 与模式切换竞态（`6cfdb5c`）。
- 预热首次事件合成并修正蓝牙流模式大小写（`f1af285`）。
- 评审修复：cue 授权/`schedule_cue` 竞态与 mid-block 模式切换、当前
  generation 退役保护、WaveformRuntime 锁/暂停并发、legacy waveform 兼容
  清理、`audio_capture` 旧 `probe` 位置签名兼容、StageMountPort
  `stage_factory` 注入。

### 验证（Verification）

- 全量 unittest **2686 tests OK（skipped=11）**。
- `tools/baseline_measure.py --section all` 与改造前基线对比：1870 个确定性
  字段 0 差异；`waveform.output_sha256` 一致；`speaker.plan_count=13`；
  `worst_case.degraded=False`、`drops=0`。
- `.venv/bin/python3 -m compileall -q ds5 ui tools tests` 与 `git diff --check`
  通过。
- 多轮独立代码评审最终 APPROVE；无 CRITICAL/MAJOR，后续 MINOR 已修复并补
  回归测试。
- 硬件 pending 项（真机 USB/BT 同步、听感、延迟实测、profile 生成等）保持
  不变；无新配置默认值/wire/第三方依赖。

## [0.4.0] - 2026-12-25

> v0.4.0 Wave5 收尾：**offline foundation + opt-in 能力完成，不是
> issue-complete**。本版只做集成审计、默认关闭/旧路径回归、baseline 与文档/
> ADR 状态收尾，**无新功能、无新配置键**；Wave4/Wave5 均无新增 wire/外部
> 协议，0.4.0 范围唯一可选协议字段是 0.3.11 ADR-0016 的向后兼容
> `due_sample`/`capabilities`（默认 `event_scheduler_enabled=False` 不广告，
> 旧 hello/welcome/事件形状逐字兼容）。默认行为保持 v0.3.8 逐样本/逐字节
> 兼容，所有新能力默认关闭或 opt-in；原验收 checkbox 保持 `[ ]`；真机
> pending 与 P2-10 Stage B/C（v0.5.x）不变。

### 变更（Changed）

- 集成审计与发布收尾：更新 `docs/roadmap-issues.md`、ADR-0004/0012–0018 与
  ADR 索引说明、`GLOSSARY.md`（v0.4.0 关键术语）与 `README.md` 安装脚本路径；
  `VERSION` 更新为 `0.4.0`；`ds5/__init__.py` 版本 fallback 同步为 `0.4.0`，
  `tests/test_audio_probe.py` 增加 `monitor_pipewire`/旧 `monitor` 文案直接断言
  （+3 项测试，总测试数 2382）。无新功能/配置变化，旧 `DEFAULTS` 16 键、
  默认 argv、旧 golden、`RuntimeStatus` 六视图/`SCHEMA_VERSION=1`、
  `Bridge.observe()` 9 键与 `debug_metrics()` 17 键保持不变。
- 文档统一 P0-02 数值为 `tools/baseline_measure.py --section
  downsample-quality` 的 0.35 s baseline 口径（100 Hz THD quality
  `-43.035 dB` vs legacy `-42.359 dB`，改善约 `0.676 dB`；`residual_rms`
  `0.2255 LSB` vs legacy `0.1285 LSB`，仍更差）；历史 0.3.10 条目按同口径
  校正并注明时长，不混用 0.5 s 测试口径。

### 已知未达成 / pending（不宣称硬件达标）

- P0-02：`residual_rms`/noise floor 仍劣于 legacy（`0.2255` vs `0.1285 LSB`，
  THD 改善约 `0.676 dB`，0.35 s baseline 口径）；固定规格下原验收“底噪优于
  旧实现”未达成，默认保持 legacy，BT A/B 与切默认 pending。
- P1-06：未生成 hardware profile；DualSense 实测频响/补偿前后/热/削波/左右
  一致性 pending，3k→48k 反卷积研究 pending。
- P1-08：系统音频（PipeWire 系统输出）与触觉同步、45k/Opus 校准/长漂移与
  真机延迟阈值 pending。
- P2-09：未核实扳机模式（feedback/resistance/weapon/bow/vibration 等）无命名
  API，仅 `effect_off()`/调用方原始 11 字节；真机模式字节 capture/共存 pending。
- P2-10：仅 Stage A 离线完成，Stage B/C 延期 v0.5.x；双真实控制器 pending。
- 其余真机 pending 不变：P0-01 USB/BT 实录/听感、P0-03 USB/BT p50/p95 与
  0x10 弱链路、P0-04 并发/内核 FF 实测、P1-05 真实素材听感/长跑/省电、
  P1-07 真实 PipeWire 4ch/端到端延迟/ALSA-Pulse 回归/真实 pw-dump fixture；
  P1-07 按应用/流采集仅研究记录并延期。

### 验证（Verification）

- 全量 unittest **2382 tests OK（skipped=5）**。
- `tools/baseline_measure.py --section all` 通过。
- `tools/ds5_benchmark.py --mode boundary --strict` 与
  `--mode performance --strict` 通过。
- `tools/gen_haptic_fir.py --check` 通过。
- Wave5 只读审计确认：无默认路径、旧配置（旧 16 键 `DEFAULTS`/默认 argv/
  golden）、旧 `RuntimeStatus` 六视图/`SCHEMA_VERSION=1` 与 `Bridge` schema
  （`observe()` 9 键、`debug_metrics()` 17 键）回归；原验收 checkbox 均保持
  `[ ]`；无新增密钥/凭据/隐私数据。

## [0.3.13] - 2026-12-24

> v0.4.0 Wave4：交付 P1-05 触觉素材播放、P1-06 执行器响应校准离线部分、
> P1-08 扬声器 cue 同步离线部分与 P2-09 控制任务调度/Engine 接线；
> 所有新能力默认关闭或 opt-in，配置键与默认路径不变，旧路径逐样本/逐字节
> 保持一致；真机素材/补偿/同步/灯效/扳机共存与系统音频/45k-Opus 校准仍
> pending，原验收 checkbox 保持 `[ ]`。

### 新增（Added）

- P1-05 触觉素材播放（ADR-0014）：
  - `ds5/wav_asset.py`：仅标准库严格 RIFF/WAVE 解析（PCM16/24/32、float32、
    EXTENSIBLE GUID/valid bits/channel mask、48k stereo；拒绝 truncated/chunk
    越界/奇数 pad/重复 fmt-data/未知 chunk 尾随数据/24-bit 符号扩展错误/float
    非有限或越界；`asset_*` 错误码；不导入 NumPy）。
  - `ds5/haptic_assets.py`：**`manifest.json` 必须存在，不做无 manifest 目录
    扫描**；schema=1、≤64 KiB、固定结构
    `{schema:1, assets:[{id, variants:[{name,file}]}]}`，每个 asset variants
    非空、名称唯一且必须有 `default`；未知 key/重复/非法路径/缺失/损坏整库
    fail-closed；根目录与文件 owner/权限/无符号链接/`O_NOFOLLOW` 相对 dirfd/
    有界读取/读中变化检测；文件数/大小/时长/缓存字节上限；确定性变体
    `sha256(effective_seed:asset_id)` 取模；LRU 淘汰不影响持有引用；导入/
    list 不加载 NumPy。
  - `ds5/waveform_player.py`：`WaveformSource.render_at` 实现；**本地游标只在
    `render_at` 调用时推进**（pause/hold/mute/`render_waveform=False` 不跳帧）；
    请求字段校验；forward loop 5 ms（240 帧）接缝交叉淡化、首次回绕后有效周期
    `L-240`；raised-cosine 包络、balance-law pan、线性 intensity；priority
    严格高于最低才抢占、同优先级不抢、最旧 victim；8 voice 硬上限 + 4 tails；
    每块 start cap 2 独立计数、drain cap 8、队列 64 满拒绝不淘汰；预分配零
    稳态分配、持有输出不被覆盖；float64/float32 后有限性与安全幅值校验；
    play_id 永不复用。
  - `ds5/engine.py`：`waveform_play/waveform_stop/waveform_stop_all/
    waveform_status/waveform_reload_assets/waveform_list_assets`；控制线程
    解码/入队、音频线程只渲染；`asset_disabled/asset_dir_missing` 稳定处理；
    默认关闭不构造 bus/player/library。
  - CLI/UI：`ds5/cli.py` 支持 `ds5ctl waveform list|play|stop|status`；`list`
    离线不导入 NumPy/Engine；`play` 前台临时 Engine 但只读配置、必须配置已
    启用 waveform+bus、不临时覆盖；`stop|status` 无守护进程/本地 IPC 返回
    `waveform_cli_no_daemon` 退出码 2（跨进程控制延期）；`ds5ctl` 仅 waveform
    `play` 需要依赖（顶层 `status` 仍按既有规则）。`ui/haptic_page.py` 仅在
    第二组“声音触觉体验”内条件显示“素材试听”行，不新增顶层分组。
  - `tools/haptic_probe.py`：合成 48k stereo PCM16 扫频/脉冲（无版权）与
    `--offline` HapticBus/WaveformPlayer 校验；离线输入 `O_NOFOLLOW|
    O_NONBLOCK`/fstat regular/≤64 MiB/≤30 s/帧数/渲染硬上限/读中变化检测与
    固定退出码 2/3/4。
- P1-06 执行器响应校准离线部分（ADR-0018）：
  - `ds5/actuator_profiles.py`：仅标准库 schema1；**必填 `provenance` 固定键
    `{kind ∈ synthetic|external_wav, absolute_calibrated: bool,
    research_pending: bool}`**，未知 key 拒绝；transport 匹配 `usb→usb`、
    `bt→bt`、`bt_bridge_virtual_usb→{bt, bt_bridge_virtual_usb}`（多候选仍
    `ambiguous_profile`）；存储 `actuator_profiles/` 0700、`<device_key>.json`
    0600（**load 严格校验 0600，非 0600 隔离 `unsafe_permissions`**）、
    ≤256 KiB、损坏 `.corrupt[.N]` 隔离、禁 NaN/Inf/重复 key；原子写 dir_fd/
    `fchmod 0600`/`fsync`/`os.replace(src_dir_fd,dst_dir_fd)`；load
    stat/fstat 校验 regular/uid/mode 0600 与读中一致性；原始身份不落盘。
  - 频响与约束：自适应全频带 20 Hz–Nyquist 密集网格 + biquad 极/零点邻域
    `(1-r)` 扫描；BT 始终从系数推导 Q 并校验自报一致性；headroom/max_boost
    `[0,12]`；有效提升 `min(config, profile, 6)-headroom`；USB 20–1500 Hz、
    BT/虚拟 20–1000 Hz；BT ≤2 biquad/禁 FIR/1 kHz 以上 ≤0 dB/≥1.4 kHz
    相对 1 kHz ≤ +0 dB；crosstalk 仅记录。
  - `ds5/actuator_compensation.py`：48 kHz 逐声道
    `polarity→gain→biquad/FIR→delay`，状态连续；NaN/Inf/形状错/溢出旁路并
    清状态计错。`ds5/haptic_output_stage.py`：固定 `compensator → 最终
    limiter（仅 applied=True）→ delay ring`；默认 no-op。
  - `ds5/engine.py`：输出链 `DSP→mixer→bus→stage→_write_audio`；仅匹配
    profile 执行补偿+limiter，无匹配/禁用逐样本旁路；EventServer 无 inbox
    仍运行 stage；虚拟 USB 用 BT 模型；hold/disabled/sink_mute/BT IDLE 调
    `pause_modes()`，重开/teardown 清 stage；晚到 profile 只替换 compensator
    并保留 delay ring；generation/stale/deferred cleanup 加固。
  - `tools/fit_actuator_model.py`：`--domain 48000` only（3k 显式报错，不做
    3k→48k）；`--transport usb|bt|bt_bridge_virtual_usb`（默认 usb），
    USB 20–1500 Hz、BT/虚拟 20–1000 Hz、BT 类 `research_pending=True`；
    合成受控对象/外部 WAV 拟合；扫频 1–3 s、raised-cosine 20–50 ms、
    peak ≤0.12 FS/abort >0.15 FS、总活跃 ≤5 s、冷却 ≥30 s、DC=0、测量强制
    旁路补偿；外部 WAV 单次 `O_NOFOLLOW` 打开/fstat regular/≤64 MiB/有界
    读取/≤5 s/复用 wav_asset 严格解析/float 有限且 `[-1,1]`；输出原子写
    0600，失败不改旧 profile；不生成 hardware profile。
- P1-08 扬声器 cue 同步离线部分（ADR-0014）：
  - `ds5/speaker_sync.py`：`DelayRing` 最大 200 ms（9600 帧）正向延迟；
    `SpeakerCueLane` 单条 2 s、总容量 480000 帧、队列 64、drain ≤4、
    int16/有限 float32/64；固定 12 字段 `speaker_cue_status()`；token 永不
    复用；cancel queued/playing 语义；`clear_now()` generation 二次校验；
    `pause_clear` 5 ms fade-out/恢复 5 ms fade-in/丢弃 late cue；
    `resolve_sync_plan` 四组合真值表/目标侧/手动覆盖/clamp/auto 离线模型；
    `speaker_timebase`（48k/45k/Opus 10.667 ms/quality 5.323 ms/
    `measured=False`）；`SpeakerReservoir`/Opus 未改。
  - `ds5/engine.py`：`_write_audio` ch0/1 加性 cue + clip[-1,1]；API
    `schedule_speaker_cue/cancel_speaker_cue/clear_speaker_cues/
    speaker_cue_status`；`HapticDelayRing` 位于输出 stage 末尾；BT 模式缓存
    （USB/无 bridge 固定 FULL、BT bridge 初始/断连/重开 IDLE、observe 异常
    保留上次有效值、仅实际活动 bridge 使用 FULL/HAPTICS/IDLE）；FULL↔
    HAPTICS 保留 haptic delay，IDLE pause/clear。
- P2-09 控制任务调度（ADR-0013）：
  - 新增 `ds5/control_tasks.py`（`TaskStep/ControlTaskSpec/TaskStartResult/
    ControlTaskScheduler`）与 `ControlCoordinator.claim_active()`；Engine
    仅在 enforce+coordinator 惰性创建 scheduler，`_tick` 约 20 ms 驱动，任务
    开始 claim 全部字段、首 tick 立即写 `at_ms=0`；只释放自有 claim、不调用
    全局 `release_all`/`release_pending`；Bridge 先停时检测 stale；释放失败
    只重试自有 claim；tick 异常隔离；`task_id` 规则 1..64 字符
    `[A-Za-z0-9_.:-]`；Engine API `control_task_start/cancel/cancel_all/
    status` 固定结构；未核实扳机模式仍无命名 API，仅 `effect_off()` 与原始
    11 字节。
- baseline 与测试工具：`tools/baseline_measure.py` 新增 `waveform`/`speaker`
  sections，`worst_case` 覆盖完整 `Engine._process_block`（默认关闭与全
  opt-in 2000×480 帧，环境/阈值/degraded/active observer/JSON），新增
  `tests/test_worst_case_perf.py`。

### 变更（Changed）

- 默认与兼容：所有新能力保持默认关闭/opt-in（`waveform_bus_enabled=False`、
  `haptic_waveform_enabled=False`、`haptic_assets_dir=''`、
  `speaker_cue_enabled=False`/`speaker_sync_enabled=False`、
  `haptic_compensation_enabled=False`、`control_arbiter_mode='off'`）；配置键
  与默认路径不变，旧路径逐样本/逐字节不变。
- CLI/UI：`waveform stop|status` 明确无守护进程/本地 IPC 返回
  `waveform_cli_no_daemon` 退出码 2；UI 只新增第二组内条件行，不新增顶层
  分组；`ds5ctl` 仅 waveform `play` 需要依赖（顶层 `status` 按既有规则）。
- 输出链：固定 `DSP→HapticMixer→HapticBus→HapticOutputStage
  （compensator→limiter 仅 applied→delay ring）→_write_audio→speaker cue
  ch0/1`；仅补偿实际 applied 时运行最终 limiter，仅 haptic delay 不经过
  limiter。
- 文档：ADR-0014/0018/0013 追加“0.3.13 实现状态与冻结细节”；路线图更新
  P1-05/P1-06/P1-08/P2-09 与当前进度（Wave4 完成、Wave5 0.4.0 收尾待做），
  原验收 checkbox 保持 `[ ]`；更新本变更记录与 `VERSION`（ADR 状态保持
  Proposed）。

### 修复（Fixed）

- 审查修复—频响/Q：全频带 20 Hz–Nyquist 网格 + 极零点 `(1-r)` 邻域扫描；
  BT 始终从系数推导 Q、自报不一致拒绝 `bt_q_mismatch`；headroom/max_boost
  严格 `[0,12]`。
- 审查修复—外部 WAV/探针：fit 外部 WAV 单次 `O_NOFOLLOW`/fstat regular/
  ≤64 MiB/有界读/≤5 s/严格 wav_asset/float 有限 `[-1,1]`；`haptic_probe
  --offline` 增加 ≤64 MiB/≤30 s/帧数/渲染块与读中变化上限。
- 审查修复—原子写/权限：profile 与 fit 输出 dir_fd 原子写、`fchmod 0600`、
  `fsync`、`os.replace(dir_fd)`，失败不覆盖旧文件；load 再次 fstat 校验
  regular/uid/mode 0600；manifest/文件 owner/权限/符号链接/TOCTOU 拒绝。
- 审查修复—播放器：稳态零分配与输出池引用计数复用（持有输出不被覆盖）；
  float64 与 float32 窄化后有限性/安全幅值校验；本地游标冻结/不跳帧；队列
  满拒绝不淘汰；tail/voice 上限与 start/drain cap；play_id 不复用。
- 审查修复—引擎 transport/stale/deferred cleanup：物理 USB 优先残留
  bridge、raw BT 无 live bridge 固定 FULL、virtual USB 走 bridge；仅活动
  bridge 使用 FULL/HAPTICS/IDLE；observe 异常保留上次值；stale 块不推进新
  generation 时钟/mixer/stage/cue/player（hold 分支 `_audio_io_lock` 内二次
  校验）；发布/teardown 超时 deferred cleanup 只在 `_audio_process_lock` 下
  清理且绝不清理当前/新 mixer；cue active/paused 矩阵。
- 审查修复—同步 lookahead：`opus_lookahead_ms` 有限且 0..1000 ms 校验（同步
  关闭时也拒绝非法值）；DelayRing 200 ms clamp、cue token/cancel/pause_clear/
  clear_now generation 二次校验与 5 ms fade；BT HAPTICS/IDLE 边界。
- 审查修复—task_id/释放：task_id 1..64 `[A-Za-z0-9_.:-]`、篡改 spec claim 前
  拒绝；scheduler 只释放自有 claim、外部释放检测 stale、tick 异常隔离。
- 审查修复—baseline：active render observer 安装/调用缺失或未命中直接失败
  （不再静默计时旁路路径）；记录环境/阈值/degraded 标记。
- 审查修复—manifest/external evidence：manifest 必须存在（无 manifest 扫描
  fail-closed）；`external_evidence` 默认 False、`absolute_calibrated=true`
  无证据拒绝，fit `--external-evidence` 返回 `external_evidence_not_supported`
  且不写输出。

### 测试（Tests）

- 新增：`tests/test_wav_asset.py`、`tests/test_haptic_assets.py`、
  `tests/test_waveform_player.py`、`tests/test_waveform_cli.py`、
  `tests/test_waveform_engine_integration.py`、`tests/test_haptic_probe.py`、
  `tests/test_speaker_sync.py`、`tests/test_speaker_cue_lane.py`、
  `tests/test_haptic_delay_ring.py`、`tests/test_haptic_output_stage.py`、
  `tests/test_actuator_compensation.py`、`tests/test_actuator_profiles.py`、
  `tests/test_fit_actuator_model.py`、`tests/test_control_tasks.py`、
  `tests/test_wave4_control_engine_integration.py`、
  `tests/test_wave4_output_stage_integration.py`、
  `tests/test_wave4_speaker_engine_integration.py`、
  `tests/test_worst_case_perf.py`。
- 扩展：`tests/test_baseline_measure.py`、`tests/test_ui_logic.py`、
  `tests/test_engine_events.py`、`tests/test_wave1_integration.py`。
- 全量 unittest **2379 tests OK（skipped=5）**；`tests/test_worst_case_perf.py`
  在全量运行通过（loose，degraded=False）；`git diff --check` 通过。真机
  pending：真实素材听感/欠载/省电、DualSense 实测频响/补偿前后/热/削波、
  系统音频与触觉同步/45k-Opus 校准/长漂移、真实灯效/扳机共存与异常退出恢复。

### 性能（Performance）

- 命令：`PYTHONPATH=/usr/lib/python3.14/site-packages ./.venv/bin/python3
  tools/baseline_measure.py --section worst_case`（loose profile，
  `DS5_PERF_STRICT=''`）。
- 环境：AMD Ryzen 5 7500F 6-Core Processor，12 CPUs，Linux
  7.3.7-2-cachyos x86_64（glibc 2.44），Python 3.14.10，NumPy 2.5.5，
  SciPy 1.18.1，load `[5.104, 4.487, 3.833]`（仅本机本次；不跨环境比较）。
- 默认关闭（2000×480 帧，20 s 等效）：p50/p95/p99=0.2496/0.3569/0.4556 ms，
  drops=0，write_ms p50/p95/p99=0.0101/0.0152/0.0185，cue_drain_ms=0/0/0。
- 全 opt-in（24 event + 8 waveform + 4 tails + 8 layers + 最大补偿
  4 biquad/128 FIR/1024 delay + 延迟环 + speaker cue）：p50/p95/p99=
  2.9218/3.2876/3.7235 ms，drops=0，write_ms p50/p95/p99=
  0.0495/0.0687/0.0866，cue_drain_ms p50/p95/p99=0.0019/0.0027/0.0045。
- 阈值：default_off loose 9.5/20.0 ms、strict 4.0/10.0；opt-in loose
  9.5/20.0 ms、strict 6.0/10.0；本次 loose 全部通过，`degraded=False`（未
  走 8→4 降级，未放宽阈值）；fake sink/时钟、单线程、无真实音频/后台线程/
  硬件，不宣称真机延迟。

### 说明（Notes）

- 0.4.0 离线完成范围：P1-05 素材解析/安全/manifest/播放器/Engine API/CLI
  list+play/UI 试听/探针；P1-06 schema/存储/选择/补偿器/输出 stage/拟合
  工具（不生成 hardware profile）；P1-08 cue lane/delay ring/离线 timebase/
  Engine 接线；P2-09 控制任务调度/Engine API。延期/未支持：CLI 跨进程控制/
  守护进程/本地 IPC（`waveform_cli_no_daemon`）；外部校准证据链路
  （fail-closed）；未核实扳机命名模式（仅 `effect_off()` + 原始 11 字节）；
  3k→48k profile 反卷积/群延迟补偿研究；系统音频同步真机阈值、45k-Opus
  校准与长漂移；P2-10 Stage B/C（v0.5.x）。
- 未进行真机验收、未编造实测；所有原验收 checkbox 保持 `[ ]`，ADR 状态保持
  Proposed；无新增密钥/凭据/隐私数据。

## [0.3.12] - 2026-12-24

> v0.4.0 Wave3：交付 P1-07 纯 PipeWire 采集策略（opt-in，默认 `legacy`）、
> P0-04b 输出所有权/`ControlSink`/`observe`/`enforce`（默认 `off`）与 P0-01
> `HapticBus`/`PcmStreamSource`/Engine 集成（默认 `waveform_bus_enabled=False`）；
> **P0-04 离线部分（P0-04a+P0-04b）至此完成**；P1-05 素材播放/
> `WaveformPlayer`、P1-08 扬声器 cue 与 P2-09 控制任务/灯效/扳机 raw payload
> 调度仍 Wave4 未实现；真机并发/内核 FF、4ch DualSense 采集、真实端到端
> 延迟与 ALSA/Pulse 回归等仍 pending，原验收 checkbox 保持 `[ ]`。

### 新增

- P1-07 采集策略（ADR-0017）：新增 `ds5/audio_capture.py`：
  `resolve_monitor_target`（优先级 `capture_sink > engine_sink > 模式默认`；
  pulse 循环去 `.monitor` 唯一所有者；pipewire 原样节点名；`tuning=None`
  安全）；`resolve_capture_monitor_plan`（`audio.resolve_monitor_plan(target,
  target, fn)` 统一 `AudioError`、默认 `audio.pulse_sink_channels`、拒绝
  `.monitor`、`plan.target==target`）；`open_pulse_monitor_policy`/
  `open_pure_pipewire_monitor`（失败 `close`/清理、仅成功后设置
  `capture_mode`/`target`、DualSense 双声道/未知布局拒绝下混）与
  `monitor_plan_for_mode`/`capture_default_sink` helper。`ds5/audio.py`
  新增 `PwSinkLayout`、`pw_list_sinks`/`pw_default_sink`/`pw_sink_layout`/
  `pw_sink_node_id`（解析 `pw-dump` metadata `default.audio.sink` 与 Node
  `audio.channels`/`audio.position`）；`MonitorTap` `pure_pipewire` 分支
  不追加 `.monitor`，`_spawn_pwcat` 加 `-P stream.capture.sink=true`；旧
  非 pure 命令/旧 argv 不变，latency/process 校验与 telemetry 保持。
  `ds5/audio_backend.py` 新增 `monitor_policy_capability`/
  `open_monitor_policy`（legacy 完全旧 `open_monitor`；pulse/pipewire/auto
  分派与一次跨模式回退；`PipeWireBackend.sink_channels` 仍返回 2，policy
  pulse/refresh 统一 `audio.pulse_sink_channels`；`select_backend` 不变）。
  `ds5/audio_probe.py` 旧 `monitor` 键/值/文案不变，新增 `monitor_pipewire`
  （opt-in/真机待验证文案）。`ds5/mic.py` 新增
  `capture_policy='legacy'|'auto'|'pulse'|'pipewire'` 与 `source_pipewire`；
  legacy 旧代码/守卫/argv 逐字不变；pipewire 仅 `pw-cat` 绕过 Pulse 输出
  backend 旧守卫；pulse 仅 `parec`；auto 一次回退且 pwcat 优先
  `source_pipewire`；默认 pwcat 无 `--latency`、默认 20/10 argv 不变。
  `ds5/engine.py` 非 legacy `_try_open_monitor`/`_refresh_tap_if_needed`
  使用 policy capability/`open_monitor_policy`、同一 target 表达式与已保存
  实际 `_capture_mode`（auto 回退后为 `pipewire`），pulse plan/refresh
  统一 `audio.pulse_sink_channels`，同步 `_monitor_target`/`_default_sink`/
  `_tap_channels`，连续 tick 不重开；legacy/旧 fake backend 完全旧分支；
  `_sync_mic` 按 policy 解析与构造 `MicBridge`（legacy 旧构造不变）。
  本机 PipeWire 1.6.12 只读验证 `pw-dump` metadata `default.audio.sink`
  `{"name": "<node-name>"}`、Node `audio.channels`/`audio.position` 与 2ch
  `pw-cat ... -P stream.capture.sink=true --target=<sink> -` 被接受并产出
  原始数据；新增 `docs/spikes/p1-07-pipewire-capture.md`（研究记录与
  真机 PoC 门禁；**按应用/Wine 插件未实现**，不纳入 0.4.0 功能完成；4ch
  DualSense、真实端到端延迟、纯 ALSA/Pulse 回归与真实 `pw-dump` fixture
  固化仍 pending）。
- P0-04b 输出所有权/ControlSink（ADR-0013）：新增 `ds5/control_sink.py`：
  `ControlClaim`、`TriggerPayload`（仅原始 11 字节，不解释模式）、
  `LightState`（RGB/brightness/player_leds/lightbar_setup + `MISSING`）、
  `ControlSink` ABC、`Memory`/`Bt`/`Hidraw` sink（USB `hidraw_advisory`、
  `kernel_observable=False`）、`ControlCoordinator`（`off`/`observe`/
  `enforce`、claim/write/释放、重叠拒绝、token 不复用、有界重试
  `release_all(max_attempts=2, retry_delay_ms=5)`/`release_pending`、固定
  snapshot schema/冲突/失败脱敏、单侧 trigger `effect_off`、LED 组
  `RELEASE_LEDS` 0x08、speaker `base_seen` 恢复、失败不污染）。
  `ds5/bridge.py` 新增 `control_arbiter_mode` 与
  `configure_control_arbiter`；enforce `control_write`/`_control_overlay`/
  `_effective_common47()` 全路径（`on_hid_out` 即时 `0x31`、`stream_step`
  `prepare_write`、fallback）；observe `note_app_control_write` +
  `_observe_lock` + host-side differing write（不宣称精确 kernel 归因）；
  `stop_all` 在 enforce 先释放再清理并跳过旧左右 trigger off，off/observe
  保持旧 mic off + trigger off；`_cleanup_done`/`_finish_close` 后拒绝；
  `Bridge` 委托 `control_snapshot`/`control_status`/
  `note_app_control_write`；`observe()` 9 键与 `debug_metrics()` 17 键
  不变。`ds5/engine.py` 向 Bridge 传 `control_arbiter_mode`（旧 fake 回退）；
  USB enforce 创建 `HidrawControlSink` coordinator；observe 安装
  `ObservedLink` 记录 intent 并原样转发（输出字节不变）；enforce
  `_apply_speaker` 经内部 speaker claim；`_close_link` 在 enforce
  `release_all` 且不发旧 trigger off，off/observe 旧行为逐字；新增
  `control_status()`/`control_snapshot()`；
  `RuntimeStatus.telemetry()['control']` 固定默认 schema 并保留未知键
  （17/9/六视图/`SCHEMA_VERSION=1` 不变）；默认 `control_arbiter_mode='off'`
  零变化。
- P0-01 HapticBus（ADR-0014）：新增 `ds5/haptic_bus.py`：`WaveformSource`、
  `HapticBus`（240 帧逐帧 `m`、raw residual/单次 limiter/安全尾音、
  active↔inactive 连续性、短块/高幅值/NaN 异常回退、多源、pause/resume/
  `reset(clear_sources)`、无源原样返回 bed 零拷贝）与 `PcmStreamSource`
  （40 ms ring/短锁/drop-oldest/finish/partial de-click ramp/underrun
  计数）。`ds5/engine.py` 默认 `waveform_bus_enabled=False` 不创建/不调用/
  逐样本不变；启用时 start/音频重开按配置创建，`_process_block` 在
  DSP→mixer 之后、`_write_audio` 之前以块起始 `SampleClock.position` 调用
  `bus.render`；禁用/校准 hold pause 不消费 source；`_sink_mute`
  `render_waveform=False` 不消费；默认关闭无额外开销；**P1-05 素材播放/
  `WaveformPlayer` 与 P1-08 扬声器 cue 仍 Wave4 未实现**。
- 测试：新增 `tests/test_audio_capture_policy.py`、
  `test_pw_select_backend_policy.py`、`test_pw_monitor.py`、
  `test_micbridge_pwcat_pulse_backend.py`、
  `test_monitor_target_default_priority.py`、
  `test_audio_capture_sink_override.py`、`test_control_sink.py`、
  `test_control_sink_lifecycle.py`、`test_control_observe_bt_app_intent.py`、
  `test_bridge_control_paths.py`、`test_haptic_bus.py`、
  `test_haptic_bus_limiter_once.py`、`test_haptic_bus_ramp_short_blocks.py`、
  `test_haptic_bus_source_end.py` 与 `test_wave3_engine_integration.py`
  （38 项）；并追加 `tests/test_runtime_status.py` 等控制快照用例。

### 变更

- 默认与兼容：`audio_capture_backend='legacy'`、`control_arbiter_mode='off'`、
  `waveform_bus_enabled=False` 为默认；旧默认 argv/golden/键集合/行为逐字
  不变；`select_backend` 输出选择不变；`control_status`/telemetry 控制字段
  为固定 schema 扩展，不扩 17/9/六视图/`SCHEMA_VERSION=1`；关闭开关即回退
  旧路径。
- 范围：**P0-04 离线部分至此完成（P0-04a+P0-04b）**；真机并发/内核 FF/
  灯效/扳机共存仍 pending；P2-09 控制任务/灯效/扳机 raw payload 调度仍
  Wave4 未实现；P1-05 素材播放/`WaveformPlayer` 与 P1-08 扬声器 cue 仍
  Wave4 未实现；P1-07 按应用/Wine 插件仅研究记录（未实现）。
- 文档：ADR-0017/0013/0014 追加“实现状态（0.3.12）”小节，ADR-0002 追加
  纯 PipeWire 采集 target/延迟未实测注记（状态均保持 Proposed）；新增
  `docs/spikes/p1-07-pipewire-capture.md`；`docs/roadmap-issues.md` 更新
  P0-01/P0-04/P1-07 的 v0.4.0 状态（原验收 checkbox 保持 `[ ]`）；更新本
  变更记录与 `VERSION`。

### 构建与测试

- 全量 unittest **2009 tests OK（skipped=5；本机 venv 复跑 skipped=13，
  差异为 PyGObject 与可选硬件/实况 smoke 跳过）**；
  `tests/test_wave3_engine_integration.py` 38 项通过；新增采集/控制/触觉
  测试文件全部通过；旧默认 argv/golden/键集合/行为不变；
  `git diff --check` 通过。真机 pending：P1-07 4ch DualSense/端到端延迟/
  ALSA-Pulse 回归/真实 `pw-dump` fixture、P0-04b 并发与内核 FF/灯效/扳机
  共存、P0-01 USB/BT 实录与延迟。

## [0.3.11] - 2026-12-24

> v0.4.0 Wave2：交付 P0-04a（协议/时间线/inbox/能力协商，opt-in）与 P2-10
> Stage A（设备身份/能力表/固件快照/只读发布）；**默认 `event_scheduler_enabled=False`、
> `device_capabilities_enabled=False`，旧形状/旧键/默认行为无回归**。P0-04b
> 输出仲裁/`ControlSink`/`observe`/`enforce` 尚未实现（Wave3）；真机并发/内核
> FF/重连与双真实控制器仍 pending，原验收 checkbox 保持 `[ ]`。

### 新增

- P0-04a 协议/调度（ADR-0016）：`Event.due_sample: int | None = None` 追加末尾
  （位置参数/冻结/哈希/相等保持），0.3.8 同模块 5 字段 pickle 缺少属性时回落类
  默认 `None`；wire `due_sample` 缺失/显式 `null` 接受，校验顺序
  `event → variant → intensity → pan → seq → due_sample`，非法值精确返回非致命
  `bad_request / due_sample must be an integer in [0, 2**53-1]`，未知额外键忽略、
  studio 路径不变。
- 能力协商：hello/welcome 可选 `capabilities: ["due_sample"]`，`parse_hello`
  忽略未知键/仅保留字符串项（坏格式按空），`make_welcome(..., capabilities=None)`
  不增字段，默认/旧客户端形状逐字保持、pong 不变；old-server 无 capabilities
  时新客户端回退不发送 due。`EventServer(scheduler_enabled=False/True)` 仅启用且
  客户端请求时 welcome 广告 `due_sample`；关闭时收到 due 事件返回非致命
  `bad_request / due_sample is not enabled`，不入队、不消耗 token，限流/token
  语义不变。
- `HapticMixer` 调度：`schedule()` 实现 Event.due 与显式参数冲突 `ValueError`、
  同值接受一次、非 Event 拒绝；四阶段 `process`（旧 `take_due`+at_start →
  drain inbox 同批 `due<=start` 按 drain 顺序立即应用/未来 due 交 Timeline →
  二次 `take_due` → later+new_due 按 `(effective_due, admission_seq)` 合并）、
  clear cutoff、共享 2 event cap、容量拒绝/迟到/drop 统计；默认 status 键集合
  不变，`scheduler_enabled=True` 时新增固定键 `due_scheduler` 子字典。Engine
  `_start_event_server` 按 `event_scheduler_enabled` 接线 EventServer/
  HapticMixer；`LatencyTelemetry.record_scheduler` 接入 mixer 迟到/拒绝/drop
  计数，`RuntimeStatus.telemetry()` 始终提供字段（关闭为 0）；时钟原点四路径
  测试（启动新 clock、音频重开保持位置丢 pending、无音频不推进、stop/start 新
  原点旧 due 失效）。
- P2-10 Stage A（ADR-0012）：新增仅标准库 `ds5/device_identity.py`
  （`IdentityStore` 32 字节盐、目录 0700/文件 0600、损坏 `.corrupt` 隔离、
  加盐 HMAC-SHA256 32 hex `device_key`、规范化、原始标识不泄露；`FirmwareSnapshot`
  `source → usable_for_profile`/指纹；不可变 `DeviceIdentity`/`BridgeIdentity`）
  与 `ds5/capabilities.py`（DualSense `0x0CE6`/Edge `0x0DF2` × `usb_wired`/
  `bt_hid`/`bt_bridge_virtual_usb`/`unknown` 能力表、固定键、unknown 降级）。
- `ds5/runtime_status.py` 可选 `RuntimeSources.capabilities`（`/overview`、
  `/debug` 条件字段）；默认关闭旧六视图/`SCHEMA_VERSION=1` 不变，无 I/O/锁，
  `from_engine_like()` 兼容。`ds5/bridge.py` `BridgeBackend` 区分 0x20
  live/local/static/synthetic/unknown 来源（静态/合成不产生可用指纹，live
  短/坏降级 unknown，关闭清理），`identity_snapshot` 无原始标识、Bridge 委托、
  `observe()` 9 键不变。
- `ds5/engine.py` 生命周期发布不可变能力快照：USB 仅非虚拟 0x20 一次 live 读取，
  虚拟 USB 只读 Bridge 快照/零物理 feature 调用；开关关闭不新增 RuntimeStatus
  key，`haptic_compensation_enabled` 独立生成身份，断连清理，隐私测试。
- 测试：新增 `tests/test_event_due_protocol.py`、`tests/test_haptic_mixer_due.py`、
  `tests/test_device_identity.py`、`tests/test_device_capabilities.py`、
  `tests/test_bridge_firmware_identity.py` 与 `tests/test_wave2_integration.py`
  （13 项），并追加/覆盖既有 catalog/proto/server/mixer/engine/runtime_status/
  bridge 测试。

### 变更

- 兼容与默认：`event_scheduler_enabled`/`device_capabilities_enabled` 默认
  False；旧 hello/welcome/事件形状、默认 `HapticMixer.status()` 键、六视图/
  `SCHEMA_VERSION=1`、`Bridge.observe()` 9 键与 `RuntimeStatus.telemetry()` 旧
  字段语义保持；关闭开关即回退。
- 文档：ADR-0016 追加“实现状态（0.3.11，P0-04a）”、ADR-0012 追加“实现状态
  （0.3.11，Stage A 离线完成）”、ADR-0010 追加实现注记（状态均保持 Proposed，
  原 checkbox 保持 `[ ]`）；`docs/roadmap-issues.md` 更新 P0-04/P2-10 的
  v0.4.0 状态；更新本变更记录与 `VERSION`。
- 范围：P0-04b 输出仲裁/`ControlSink`/`observe`/`enforce` 尚未实现（Wave3），
  P0-04 仅部分完成；P2-10 Stage B/C 仍延期 v0.5.x，0.4.0 不提供多手柄同时运行，
  双真实控制器 pending。

### 构建与测试

- 全量 unittest **1763 tests OK（skipped=4）**；`tests/test_wave2_integration.py`
  13 项通过（Engine 接线/遥测/时钟原点/能力发布）；默认行为、旧形状与旧键无
  回归；`git diff --check` 通过。真机并发事件+系统音频+扬声器+内核 FF/灯效、
  真实 BT 分块 due 误差、真实设备重连/音频重开与双真实控制器仍 pending。

## [0.3.10] - 2026-12-24

> v0.4.0 Wave1：交付 P0-02 高品质蓝牙降采样（opt-in）与 P0-03 host 侧延迟
> 遥测/静态预算/probe/配置接线；**默认行为保持 v0.3.9 逐样本/逐字节/逐字 argv
> 一致**。真机 BT A/B、USB/BT 端到端 p50/p95 与 `0x10` 弱链路仍 pending，
> 原验收 checkbox 保持 `[ ]`。

### 新增

- P0-02 高品质蓝牙降采样（opt-in）：新增 `ds5/bt_haptic_fir.py`（512 taps、16 phases×32、Kaiser β=5.65、cutoff 1200 Hz、线性相位、Q1.23 int32 系数常量表、int64 累加、round-half-away-from-zero、群延迟 255.5 样本=5.323 ms）与 `ds5/btcodec.py` `QualityHapticDownsampler`（直接 48k→3k 16:1、512 输入帧→32 帧/64 B、clamp `[-128,127]`；TPDF dither 左右声道独立 PRNG、一阶误差反馈噪声整形默认关闭、零输入仅 `none/none` 严格全零；`flush`/`reset`/`close` 语义；默认仍为旧 `HapticDownsampler`/`legacy`）。新增 `tools/gen_haptic_fir.py`（生成/校验常量表，`--check` 通过，校验和 `22f301df...`）、`tools/baseline_measure.py --section downsample-quality` 与 `tests/test_bt_haptics_quality.py`；离线实测（0.35 s baseline 口径，`tools/baseline_measure.py --section downsample-quality`；0.5 s 测试口径另有数值，不混用）通带纹波 0.014122 dB（相对 100 Hz 0.009488 dB）、≥1400 Hz 阻带衰减 60.377379 dB、100 Hz THD quality -43.035 dB vs legacy -42.359 dB（改善约 0.676 dB）、dither 左右相关系数约 0.0294、480 帧 CPU p95≈0.06 ms。
- P0-03 延迟能力（host 侧离线）：新增 `ds5/latency_telemetry.py`（仅标准库、默认关闭零计时/零分配、固定 600 ring、`TELEMETRY_SCHEMA_VERSION=1`、60 s host ppm、`time.monotonic_ns` 默认基准）、`ds5/latency_budget.py`（静态组件表，`measured=False`/`pending_hardware`，output process 规则 `10 if latency==20 else max(1, latency//2)`）、`tools/latency_probe.py`（`--generate`/`--analyze` 合成标记 WAV 与错误码；硬件录制 pending）、`RuntimeStatus.telemetry()` 独立视图（六视图/`SCHEMA_VERSION=1` 不变）与 `tests/test_latency_telemetry.py`/`test_latency_budget.py`/`test_latency_probe.py`。

### 变更

- 接线与兼容：`AudioTuning` 配置透传（默认 20/10 argv 逐字不变）；`bt_haptic_silence_level`/`bt_max_pending_packets`/`bt_iso_out_queue_max`/`bt_stream_latency_byte {16,32,64}` 与 quality/dither/NS 经 Config→Engine/Bridge/BtStreamPipeline 接线；Engine/MonitorTap/Bridge 增加默认关闭的遥测钩子；新增 `tests/test_wave1_integration.py`（36 项）。旧 `downsample` baseline、旧默认 argv、旧 golden 与 `debug_metrics()` 17 键/`Bridge.observe()` 9 键/六视图均不变。
- 已知差距（如实记录，0.35 s baseline 口径，`tools/baseline_measure.py --section downsample-quality`；0.5 s 测试口径另有数值，不混用）：quality `residual_rms` 0.2255 LSB vs legacy 0.1285 LSB，低电平 512/1024 同样更差；当前固定规格下原验收“底噪优于旧实现”未达成，待评估，不宣称 noise/底噪达标。默认仍未切换，真机 A/B 后是否切默认 pending。
- 文档：ADR-0004、ADR-0015 追加“实现状态（0.3.10）”小节，ADR-0002 追加实现状态注记；`docs/roadmap-issues.md` 更新 P0-02/P0-03 的 v0.4.0 状态（checkbox 保持 `[ ]`）；更新本变更记录与 `VERSION`。

### 构建与测试

- 全量 unittest **1669 tests OK（skipped=4）**；`tests/test_wave1_integration.py` 36 项、`tests/test_bt_haptics_quality.py`、`tests/test_latency_*.py` 等通过；`tools/gen_haptic_fir.py --check` 通过；`tools/ds5_benchmark.py --mode boundary --strict` 与 `--mode performance --strict` 通过；旧 `downsample`/旧默认 argv/golden 未变。真机 USB/BT p50/p95、BT A/B 与 `0x10` 弱链路仍 pending。

## [0.3.9] - 2026-12-24

> v0.4.0 验收口径：**v0.4.0 = offline foundation + opt-in 能力完成，不是
> issue-complete**；所有真机验收 checkbox 保持 `[ ]`，真机测量/录制 pending。
> 本版为 Wave0（文档/ADR/opt-in 配置 schema），默认行为保持 v0.3.8 逐样本/
> 逐字节一致。

### 新增

- `ds5/config.py` 新增独立 `OPT_IN_DEFAULTS`/`CONFIG_SCHEMA`、`Config.sanitize` 与 `tests/test_config_opt_in.py`：34 个 opt-in 键覆盖触觉波形/素材、quality 蓝牙降采样/dither/噪声整形、静音阈值、BT 队列/延迟字节、事件调度、输出仲裁（`control_arbiter_mode=off|observe|enforce`）、延迟遥测、音频采集策略/延迟/process/sink、扬声器 cue/sync、执行器补偿与设备能力；默认全部保持旧行为；`Config.get` 支持 `data→DEFAULTS→OPT_IN_DEFAULTS→caller default`；`load` 清洗两套键并忽略未知键、`reset` 清除 opt-in 覆盖、`save` 只写 `data`；旧 16 键 `set/update` 保持 raw/NaN save 契约，新键 set/update 前 sanitize，update 原子回滚；旧 `DEFAULTS` 16 键、`Config().data == DEFAULTS`、默认保存结果与默认 argv 逐字不变。
- 新增 7 个 ADR（状态 Proposed，日期 2026-12-24，决策者“评审通过（critic APPROVE，v10）”，不声称代码已实现）：`docs/adr/0012-v040-offline-acceptance-device-identity-capabilities.md`、`0013-output-ownership-control-sink-p2-09.md`、`0014-haptic-bus-waveform-assets-speaker-sync.md`、`0015-quality-bt-downsampler-latency-telemetry-config.md`、`0016-event-due-sample-capability-inbox-clock.md`、`0017-audio-capture-policy-pure-pipewire.md`、`0018-actuator-response-calibration.md`。

### 变更

- 旧 ADR 追加勘误/更新并互链（不改写历史结论）：0001（两层总线/P1-05/P1-06 输出 stage → ADR-0014）、0002（due_sample/时钟原点/无目标值裁决/host telemetry+预算+probe/queue 配置 → ADR-0015/0016，真机 pending）、0003（off/observe/enforce、ControlSink、默认 trigger-off、raw payload、USB advisory → ADR-0013）、0004（direct 16:1 规格/dither-NS 默认关/门控解耦/close/默认 legacy → ADR-0015）、0005（`HAPTIC_SILENCE_LEVEL` 策略/direct 16:1/close 所有权/#11-13 不变 → ADR-0015）、0006（17/9/六视图不扩、telemetry 独立、queue meta、control snapshot → ADR-0015/0013）、0010（Event due_sample/旧 pickle/校验顺序/capability → ADR-0016）；0007/0008/0009/0011 未改。
- `docs/adr/README.md` 索引加入 0012–0018。
- `docs/roadmap-issues.md` 顶部新增 v0.4.0 验收口径图例（离线完成 / 真机待验（checkbox 保持 `[ ]`）/ 明确延期；明写 0.4.0 = offline foundation + opt-in，不是 issue-complete）与全局真机 pending 清单；10 项 Issue 新增“v0.4.0 状态”小节（离线部分/验收口径修订/真机 pending/延期项），保留原验收文本与未勾选状态，不勾选任何真机 checkbox；P2-10 明确 0.4.0 仅 Stage A、Stage B/C 延期 v0.5.x。
- 默认行为不变：opt-in 键默认均为旧行为；未修改 `ds5/engine.py`/`bridge.py`/`haptic_mixer.py`/`audio.py`/`btcodec.py` 运行热路径（本版仅配置 schema/文档/ADR）；真机验收/实测全部 pending。

### 构建与测试

- 新增 `tests/test_config_opt_in.py`（31 项）覆盖 schema 默认/键集合、sanitize 边界、load/迁移、set/update raw/sanitize 与原子回滚、reset/save 默认 16 键；旧测试/默认 golden/argv 未修改。
- 本版为 Wave0 文档与配置 schema 基础：全量 unittest 运行 **1563 tests OK（skipped=4）**；baseline 确定性字段与 v0.3.8 一致（仅耗时字段波动）；`tools/ds5_benchmark.py --mode boundary --strict` 与 `--mode performance --strict` 通过；Wave1–Wave5 后续验证另行执行。所有真机 checkbox 保持 `[ ]`，未进行真机测量。

## [0.3.8] - 2026-12-24

### 新增

- `ds5/haptic_profiles.py`（仅标准库）新增 `RATE = 48000` 采样率单源、`validate_profile` 与 `resolve_from_config_snapshot`：封闭 profile key、必填键/类型（非 bool 有限数值）/范围校验（`floor_pct` `[0.1,100]`、`floor_ms` `[1,60000]`、`span_hz` `[1,2000]`、`mask_floor` `[0,1]`、`onset` `[1e-3,1000]`、`accent_db` `[-120,120]`、`bands` 1–8 项且每项 6 元组 `lo>=0`、`lo<hi<=RATE/2`、`thr_db` `[-200,0]`、`gdb` `[-240,120]`、`release_ms` `[1,60000]`、`carrier` `[1,RATE/2)`、`output_gain` 缺省 `1.0` 且显式值 `[0,4]`）、未知键/缺失键/非法值抛 `ValueError` 且不修改输入，返回归一化深拷贝（标量 `float`、`bands` 新 `list[tuple]` 并包含 `output_gain`）；`resolve_from_config_snapshot` 一次读取四个 haptic 配置键，同源计算 profile（`resolve_profile` 钳制语义）与 signature（旧 `config_signature` 原始有限数值不钳制口径）。
- `ds5/dsp.py` 新增 `HapticEngine.reconfigure(profile) -> bool`：非法 profile 抛 `ValueError` 无副作用，band 数不兼容返回 `False` 无副作用，等价 profile 返回 `True` no-op，兼容 profile 先构建全部替代参数再原子提交；原地更新左右 `gl`/`gr` 的 `p`/`rise`/`fall`/`span`、`ml`/`mr` 的 `bands`/`idx`/`rel`、`carriers`/`_phases_base`/`_dphase`，更新 `profile`/`output_gain`/`_output_gain_target`。
- 新增 `tests/test_dsp_reconfigure.py`（19 项）；扩展 `tests/test_haptic_profiles.py`、`tests/test_engine_debug_studio.py` 与 `tests/test_baseline_measure.py`；覆盖 schema/快照/失败矩阵/状态保留/增益 ramp/相位连续/Engine 回退与基线确定性字段。

### 变更

- `ds5/haptic_profiles.py`：`dsp.RATE` 改为从该模块导入；`_boost_gain_db` 将频段增益结果钳制到 `[-240,120]`，修复极小正 boost 乘数生成非法 `gdb` 导致构造失败；旧 `resolve_profile`/`resolve_from_config`/`config_signature` 语义保持不变（仅极端 boost 频段增益被钳制到合法范围）。
- `ds5/dsp.py`：`HapticEngine.__init__` 与 `reconfigure` 共用 `validate_profile`，构造校验并归一化 profile、保留独立 `profile`/`gl.p`/`gr.p`/`ml.bands`/`mr.bands` 副本，非法 profile（含旧版静默回退的非法 `output_gain`/越界值）直接抛 `ValueError`；初始 `_output_gain_current = output_gain` 无启动 ramp；`output_gain` 为公开只读目标值，改值须经 `reconfigure`。构造与 `reconfigure` 共享 side/mapper/carrier 参数辅助；`reconfigure` 保留 STFT、底噪 `H`/`prev_log`/`flux_hist`/`enhance`/`lock`、频段包络 `env`、`AutoGain` 全状态、`phase`/`prev_amp_l/r`/`right_phase`/`_frac`/`_z_hop`/`_idle` 等状态；载波频率切换保持 `phase` 连续并保留右声道反相偏移，频段复用既有包络与幅度 ramp。
- `ds5/dsp.py`：输出增益变化在下一有效 `process` 块内使用 `_frac[0]` 一维 smoothstep（1 HOP=10 ms）从旧值平滑到新目标，输出保持 `(HOP,)`/`float32`/`[-1,1]` 钳制，块末提交当前值，后续块走旧标量路径（`current == target` 时）；空闲快速路径同步 `_output_gain_current` 为目标的增益，恢复有声直接使用新目标。
- `ds5/engine.py`：`_make_dsp` 改用一次 `resolve_from_config_snapshot` 同源得到 `(profile, signature)`，构造成功后才原子提交引擎与签名，快照/构造异常记录 warning 并保留旧值；`_maybe_refresh_dsp_profile` 在无引擎时调用 `_make_dsp`，廉价签名相等早退，签名变化后读同源快照并在 `sig2 == current` 时早退；有可调用 `reconfigure` 时 `True` 保持对象并提交 `sig2`、`False` 用新 profile 重建（失败保留旧）、`ValueError` 不重建而保留旧引擎、提交 `sig2` 并记录单次 warning 避免每块重复；无 `reconfigure`（如测试 FakeDsp）回退重建；禁用或校准 hold 跳过刷新，恢复后首个有效块应用。
- 行为保持与范围：默认 profile 输出、初始非 `1.0` 增益输出、空闲静音/恢复路径与 HEAD golden 逐样本一致；`_process_block` 锁/混音/时钟/静音与 `Engine.status`、`runtime_status` 投影 schema 不变，不新增锁、配置键或 UI/CLI 变更；未改 DSP 算法、`HapticMixer`/事件/蓝牙流/USB/IP/输出仲裁；未实现 P0-01/P0-04；已知问题 #11/#12/#13 未在本版修复。
- 已记录行为边界：直接向 `HapticEngine` 传非法 profile 现在抛 `ValueError`（旧版静默回退 `output_gain`）；配置改变 band 数导致结构不兼容时回退重建会丢失分析状态；`reconfigure` 与 `process` 的串行化由调用方负责（Engine 在 `_audio_process_lock` 内保证）。

### 构建与测试

- 新增 `tests/test_dsp_reconfigure.py`（19 项），扩充 `tests/test_haptic_profiles.py`（+8）、`tests/test_engine_debug_studio.py`（+14）与 `tests/test_baseline_measure.py`（+1）：覆盖默认 HEAD golden 逐样本一致、非 `1.0` 初始增益、空闲/恢复、极小 boost Engine 构造、校验/快照/失败矩阵、状态保留/更新矩阵、增益 ramp、载波相位连续、FakeDsp 回退与禁用/校准 hold 延迟刷新。
- 完整 unittest 运行 1532 项，OK；本环境跳过 12 项均为环境相关（硬件/ALSA 4 项；无 PyGObject/显示环境另 8 项托盘测试）。
- baseline DSP 确定性字段与改造前一致（`output_rms=0.009143`、`output_peak_max=0.023211`、频段能量与默认 profile/carriers 不变），`tools/ds5_benchmark.py --mode boundary --strict` 与 `--mode performance --strict` 通过。

### 文档

- 新增 `docs/adr/0011-haptic-profile-hot-reconfigure.md`（Proposed），`docs/adr/README.md` 索引加入 0011；`GLOSSARY.md` 新增触觉 DSP 配置（haptic DSP profile）；更新本变更记录与 `VERSION`。

## [0.3.7] - 2026-12-24

### 新增

- 新增 `ds5/haptic_catalog.py`（仅标准库依赖叶子）：`MISSING` 哨兵、不可变 `EventSpec`/`HapticCatalog` 与 `DEFAULT_CATALOG`（11 个瞬态事件/46 个变体、2 个层事件/5 个变体，保持顺序、默认变体与强度/声像默认值和范围）、`CatalogError(ValueError)` 及 `UnknownEvent`/`UnknownVariant`/`InvalidArgument` 子类、wire/studio 四个命名 builder（`build_wire_event`/`build_wire_layer`/`build_studio_event`/`build_studio_layer`）、层 id 校验/清洗与 `MAX_SEQ`/`MAX_LAYER_ID_LEN` 等常量；`Event`/`Layer` 冻结 dataclass 迁入该模块。
- 新增 GTK-free `ui/haptic_metadata.py`：从 `ui/haptic_page.py` 原样迁出 `EVENT_LABELS`/`LAYER_LABELS`/`DEMO_SEQUENCES`，提供 `validate_catalog()` 双向标签覆盖、演示序列引用/范围与生成层 id 唯一性/长度检查。

### 变更

- `ds5/event_proto.py`：`TRANSIENT_VARIANTS`/`LAYER_VARIANTS` 改为由 `DEFAULT_CATALOG` 生成（保持普通 dict/tuple 类型与键顺序），`Event`/`Layer` 与 `ds5.event_synth` 重导出同一类对象；`_parse_event`/`_parse_layer` 委托 wire builder，并将 `CatalogError` 精确映射为 `ProtocolError(code, msg, fatal=False)`，保留错误码/文案/校验顺序/缺失 vs 显式 `None`/`on=False` 显式字段校验/`10**400` → `bad_request`。`__module__` 变为 `ds5.haptic_catalog`，当前 pickle 可往返。
- wire 与 studio 双 profile 语义保持不变：wire 默认强度 0.6/层 0.4、拒绝布尔/非数字/非有限值与显式 `None`；studio 默认 1.0/0.0，`str()`/`float()` 强转、接受 bool/数字字符串、保持 NaN/±inf 夹取方向、`on=False` 忽略其余字段、空 id `InvalidArgument`，仅合法命令的整数 `10**400` 经 `float()` 产生 `OverflowError` 逃逸。
- `ds5/event_synth.py`：配方数值/算法/种子不变；导入时经新增 `build_recipe_tables()` 校验精确覆盖（base 与目录事件一一对应、非 default 变体必须显式 override、default 不允许 override、override 键/字段/范围合法、允许空映射、所有问题聚合为 `RecipeCoverageError(ValueError)`）；删除 `_GENERIC_RECIPE`、缺 base 静默跳过与首变体回退；新增可注入 `resolve_transient_recipe`/`resolve_layer_recipe`（未知事件 no-op、未知变体回退 default、目录声明但配方缺失抛 `RecipeCoverageError`）。
- `ds5/engine.py`：`studio_event`/`studio_layer` 改用目录 studio builder，保留签名、无 inbox 先返回 `False`、`try` 同时覆盖 builder 与 `inbox.put`、`(TypeError, ValueError)` → `False`、`OverflowError` 逃逸、`STUDIO_SESSION_ID=0` 与 `studio_clear` 行为。
- `ui/haptic_page.py`：按 `DEFAULT_CATALOG` 顺序构建瞬态/层控件，试听 handler 闭包捕获变体元组并保留 `default` 兜底，继续重导出旧标签/演示常量。
- 行为保持与范围：无 inbox 先 `False`、wire 合法命令输出与错误契约、studio 强转/溢出边界均保持；未实现 P0-04/P1-05、`due_sample`/时间戳、波形素材或素材播放引擎；已知问题 #11/#12/#13 未在本版修复。

### 构建与测试

- 新增 `tests/test_haptic_catalog.py`（21 项）与 `tests/test_haptic_metadata.py`（6 项），补充 `tests/test_event_proto.py`、`tests/test_event_synth.py`、`tests/test_engine_debug_studio.py`、`tests/test_behavior_boundaries.py` 与 `tests/test_ui_logic.py`；覆盖目录/值对象、双 profile 差异、错误映射、配方覆盖与 resolver、studio 路径、UI 元数据/页面迁移。
- 完整测试 1491 项通过，跳过 12 项均为环境相关（硬件/ALSA 4 项；无 PyGObject 环境另跳过 8 项托盘测试）。
- baseline mixer 确定性字段保持一致，`tools/ds5_benchmark.py --mode boundary --strict` 通过；timeline golden 未改并通过。

### 文档

- 新增 `docs/adr/0010-haptic-catalog-single-source.md`（Proposed），`docs/adr/README.md` 索引加入 0010；`GLOSSARY.md` 新增事件目录（haptic catalog）；更新本变更记录与 `VERSION`。

## [0.3.6] - 2026-12-24

### 新增

- 新增 `ds5/usbip/uac.py`（仅标准库）：UAC1 常量（`UAC_MUTE`/`UAC_VOLUME`/单元号/音量范围/采样率）、`decode_audio_value`/`encode_audio_value`/`coerce_audio_value` 与 `speaker_gain`/`mic_gain` 纯函数，以及线程安全的 `UacControlState`（初始为空、无版本/监听、状态锁保护、`read_mute_volume()` 单锁读取 mute+volume、`snapshot()` 返回副本）。
- 新增 `ds5/usbip/ports.py`（仅标准库）：`HidPort`/`UacPort`/`IsoPort` 端口 mixin 与 `DeviceBackend` 组合、11 个显式钩子及缺省空操作（`submit_iso_out` 默认内联调用 `on_iso_out`、`fill_iso_in` 零填充、feature 钩子默认 stall）；`UacPort` 提供 `uac_set_cur`/`uac_get_cur` 编排与懒加载 `uac_state`；`BackendHookError` 携带钩子名与原因；`_DuckBackendAdapter` 兼容非 `DeviceBackend` 对象。

### 变更

- `ds5/usbip/server.py` 移除按字符串 `getattr` 的 `_backend_call_result`/`_backend_call`、`_audio_state`/`_audio_lock` 与缓存 helper，改为显式调用端口方法及 `backend.uac_set_cur`/`uac_get_cur`；保留各调用点的 STALL/OK/零填充/回退语义、`backend.<name> failed: ...` 记录、`last_error`、trace `log.exception`/非 trace `log.warning` 与断线 `finally` 吞异常行为。`backend` 属性继续返回调用方原始对象，内部经薄 duck adapter 调用（动态解析、缺失或显式 `None` 走缺省、非 callable 仍产生 `TypeError` 并由钩子边界记录、不转发 `uac_*` 编排）；请求入口捕获当前 adapter，请求中替换 backend 下次请求生效，断线复位重新解析当前 adapter。
- `_handle_uac_ac` 走 `uac_set_cur`/`uac_get_cur`，保留 GET 先走 `get_audio_control` 覆盖、再以解析值调用 `on_audio_control`，get 覆盖不提交而 on 返回非 `None` 才提交，commit-before-encode；`limit=0`/`w_length=0`、GET_MIN/MAX/RES 与 AudioStreaming 采样率分支不变。`uac_get_cur` 仍静默忽略 `coerce_audio_value` 的 `TypeError`/`ValueError`，`OverflowError` 保持旧逃逸边界且不记录为钩子失败。
- `ds5/bridge.py`：`BridgeBackend` 调用 `super().__init__()`，删除 `audio_values`/`audio_lock`/`_audio_value`；`on_audio_control`/`get_audio_control` 改读写同一 `uac_state`（Base 钩子保持 no-op/`None`）；`_speaker_gain`/`_mic_gain` 保留私有主实现并新增公开 `speaker_gain`/`mic_gain`/`gain` 反向委托；UAC 常量从 `ds5.usbip.uac` re-export（`UAC_VOLUME_RANGES` 为隔离副本）。
- 行为收敛与记录：仅实现 `on_iso_out` 的 duck 对象经默认 `submit_iso_out` 被内联调用；backend 替换后 UAC 状态随新 backend（旧 backend 状态隔离，同一 backend 新 server 继承状态）；gain 改为单锁读取，消除旧两次锁撕裂读；`BridgeBackend` 初始化补齐 `super()`；不引入跨模块 UAC 事件总线，也不接入 Engine/BtStream/AudioRouting。
- 范围不含 ADR-0003/P0-04 输出仲裁、UAC 版本/监听机制、协议/描述符/vhci/btstream/engine/audio_routing/UI/CLI/配置修改；已知问题 #11/#12/#13 未在本版修复。

### 构建与测试

- 新增 `tests/test_usbip_ports.py` 38 项：端口 MRO/11 钩子默认值与失败矩阵、UAC 状态/常量/编解码/编排/逃逸边界、日志形态、duck adapter 转发与收敛、请求级/断线 adapter、状态生命周期与断线复位异常不逃逸。
- 完整测试 1447 项通过，跳过项均为环境相关（硬件/ALSA 4 项；无 PyGObject 环境另跳过 8 项托盘测试）。
- baseline 确定性字段保持一致，`tools/ds5_benchmark.py --mode boundary --strict` 通过。

### 文档

- 新增 `docs/adr/0009-usbip-backend-ports-uac-ownership.md`，`docs/adr/README.md` 索引加入 0009；`docs/adr/0005-bt-stream-pipeline-boundary.md` 补充 0.3.6 勘误；`GLOSSARY.md` 新增 UAC 控制状态、设备后端端口；更新本变更记录与 `VERSION`。

## [0.3.5] - 2026-12-24

### 新增

- 新增 `ds5/calibration_workflow.py`（GTK-free，仅标准库与 `ds5.calibrate`）：`CalibrationWorkflow` 深模块与不可变 `WorkflowSnapshot`/`WorkflowEvent`，拥有 preflight/会话、中心/四步/外圈引导、12 项微调、90 ms 防抖写入与失败回退、自动找外圈（顺序、取消 token、部分成功）、撤销/保存/历史命令、50 ms tick 与输入跟踪范围与关闭/重入 generation；完成结果经队列邮箱 + scheduler wake/tick drain 回到所有者线程，事件队列统一提示。
- 新增 `ui/calibration_presenter.py`（纯函数 reducer、中文文案、按钮与历史行动态使能）与 `ui/calibration_runtime.py`（`EngineCalibrationHost` 的 `read_input()` 优先 `runtime_status().input()` 且不调用 `debug_snapshot()`，`availability()` 走可用性投影/回退；`GtkCalibrationScheduler` 提供 daemon worker、`GLib.idle_add` 唤醒、`timeout_add` 防抖与 `source_remove` 取消）。
- 可用性与历史视图只经显式 `refresh_availability()`/`refresh_history()` 读取；`tick()` 注入输入时不访问 host/历史，省略输入时只读取一次输入，`snapshot()`/`history_view()` 不访问 host/历史。

### 变更

- `ds5/calibrate.py`：`CalibrationSession` 新增 `saved_baseline` 副本属性、公开 `sleep()` 与 `reload_finetune()`（保持旧协议序列、不碰 `_ft_model`）；`load_finetune()` 保留旧 wrapper 语义（info 缺失隐式 preflight、仅 `None` 创建模型、baseline 条件复制）；`FinetuneModel.set_saved()` 仅替换已保存基线而保留当前值与 undo/redo。
- `save_permanent(expected_values=None, *, history_entry=None)` 在设备保存成功（含 `pending_reboot`）后于同一会话事务内更新 `_saved_ft_baseline`/`_ft_model.saved`，并按 `saved_values` → 历史条目顺序写入；历史层内存先更新，写盘异常以 `history_error` 返回且不影响设备保存成功；保存失败不改基线、模型已保存值或历史。
- `ui/calibration_window.py` 变薄为控件渲染/按钮转发/50 ms tick 的 GTK adapter，保留 `_closed`/`_cleanup`/`open_calibration_window` 兼容；旧白盒测试替换为 workflow/presenter/adapter 等价测试。
- 行为收敛：微调写失败清 pending 不自动重试、仅值未变时回滚并保 undo/redo；保存成功清 `ft_error`、令 `sent`/模型值对齐保存值；撤销成功清 four/range/temp/after，失败保持状态并重排 pending；preflight 仅空闲重入、清会话 UI 状态但不主动撤销设备侧已完成的临时校准；save 前置拒绝不取消 timer/pending（battery/confirm 只更新 `save_result` 文案）；保存失败不改基线/历史；历史清空失败保留旧行；无新增 `baseline_measure` calibration 段，协议/工作流 trace 冻结。
- 范围不含路线图 P1-06 执行器响应校准（与本次校准交互工作流/基线重构无关；`docs/roadmap-issues.md` 未修改）；已知问题 #11/#12/#13 未在本版修复。

### 构建与测试

- 新增 `tests/test_calibration_workflow.py`、`tests/test_calibration_presenter.py`，并补充/迁移 `tests/test_calibration_protocol.py`、`tests/test_calibration_logic.py`、`tests/test_ui_logic.py`（含不调 `debug_snapshot`、轻量输入与 auto 顺序断言）；完整测试 1409 项通过、4 项跳过（硬件/环境相关）。
- baseline 确定性字段保持一致，`tools/ds5_benchmark.py --mode boundary --strict` 通过。

### 文档

- 新增 `docs/adr/0008-calibration-workflow-ownership.md`，`docs/adr/README.md` 索引加入 0008；`GLOSSARY.md` 新增校准基线、校准工作流；更新本变更记录与 `VERSION`。

## [0.3.4] - 2026-12-24

### 新增

- 新增默认输出路由模块 `ds5/audio_routing.py`（仅标准库），作为默认输出发现/分类、baseline、DualSense 3 s 一次性恢复/guard/manual 记忆、活动虚拟麦克风 claim 目标与 1 s 重试/错误文本、用户切换及 monitor 纯决策的单一所有者；提供不可变 `RoutingSnapshot`、`SwitchOutcome` 与显式 sink 命令 adapter（`BackendSinkCommands`/`AudioModuleSinkCommands`/`MicModuleSinkCommands`），无隐式 raw 回退。
- 新增共享音频环境模块 `ds5/audio_env.py`（仅标准库），统一 `STRIPPED_ENV_KEYS` 与 `host_env(env=None)`；`ds5/audio.py` 与 `ds5/audio_probe.py` 保留兼容别名/wrapper。
- `ds5/audio.py` 增加公开接缝 `run_command()`、`set_pulse_sink_volume()` 与 `pw_node_is_managed_null_sink()`，供 backend 与测试替换。

### 变更

- 默认输出路由状态从 `Engine`、`MicBridge` 与 `AudioBackend` 收拢到 `AudioRouting`：两把锁（操作串行锁与短状态锁）分离，所有 sink IO 在短状态锁外执行，IO 前后用 epoch/token 校验并单次提交；`observe`/`capture_baseline`/`ensure_virtual_sink` 支持 `output_sink` sentinel（省略复用、显式替换）。
- `Engine` 新增可选 `clock=None` 并持有共享路由实例：baseline 捕获、设备接入激活、观察快照（保留 legacy 字符串返回与 `status` 五键）、打开输出/监听刷新/tap 默认输出读取、用户切换、teardown 停用与音频 drop 重置（在 `_audio_io_lock` 外通过 epoch 重置）均委托路由层；`_sync_mic()` 以 2 s 节奏触发麦克风默认输出检查；`RuntimeStatus`/UI 读取形状与已知 drop/teardown 状态矩阵保持。
- `MicBridge` 新增可选 `sink_commands`/`routing`：启动按“读取 previous → 登记 claim → 创建虚拟 sink → 强制阻塞恢复”执行；`ensure_default_sink()` 签名不变，内部改走 `wait=False` 非阻塞跳过；成功/异常 `finally`/pump 退出/stop 按 token 释放 claim；`status()` 在锁外读取路由错误；兼容私有委托方法与 `MicModule` 动态 patch 保留。
- `AudioBackend` 移除 `restore_default_sink_after_virtual()`、`default_sink_restore_error` 及 `create_virtual_sink()` 的隐式默认输出恢复，保留传输、虚拟 sink 创建回退与 monitor 应用；命令调用改经公开接缝，已删除的 backend 恢复 API 不保留 wrapper。
- 行为保持：五键 `status` 键/类型/默认值、监听目标解析的 `AudioError` 包装、虚拟麦克风与 DualSense 恢复结果及 UI/CLI 文案不变；`sanitize_audio_env` 与 `ds5/appimage.py` 未改。
- 已知收敛：`set_default_sink` 异常时错误文本统一为 `恢复默认输出失败: {target}: {exc}`（旧部分路径缺少 `{target}`）；用户切换目标为 DualSense 时清空 baseline 并记手动 DualSense；非虚拟 `observe`/`ensure` 会让活动 claim 目标跟随用户选择；`observe` 不参与 claim 的 1 s 重试节流；`DEFAULT_SINK_RESTORE_WINDOW` 唯一来源改为路由模块。
- 范围不含 P0-03/P0-04/P1-07/P1-08、RuntimeStatus schema、`Engine.status` 126 处写入收敛、UI/CLI 文案、appimage profile 与配置项；已知问题 #11/#12/#13 未在本版修复。

### 构建与测试

- 新增 `tests/test_audio_routing.py`、`tests/test_audio_env.py`，并迁移/补充 `tests/test_audio_backend.py`、`tests/test_mic_bridge.py`、`tests/test_engine.py`、`tests/test_behavior_boundaries.py` 的路由、并发、sentinel 与兼容测试；完整测试 1329 项通过（硬件/环境相关用例跳过）。
- baseline 确定性字段保持一致，`tools/ds5_benchmark.py --mode boundary --strict` 通过。

### 文档

- 新增 `docs/adr/0007-audio-routing-ownership.md`，`docs/adr/README.md` 索引加入 0007；`GLOSSARY.md` 新增默认输出、输出路由/默认输出所有权与虚拟麦克风 claim；更新本变更记录与 `VERSION`。

## [0.3.3] - 2026-12-24

### 新增

- 新增只读运行状态投影 `ds5/runtime_status.py`（仅标准库，`SCHEMA_VERSION=1`），提供 `overview`/`haptics`/`debug`/`live`/`input`/`calibration` 六个视图与叶子 provider 接缝 `RuntimeSources`；`RuntimeStatus.from_engine_like()` 仅用于 UI fake 回退。
- `Bridge` 新增公开只读观察接口：`BridgeBackend.mic_summary()`、`Bridge.mic_summary()`、`Bridge.mic_status()`（pass-through 保留异常/非 dict/缺键分支）与 `Bridge.observe(include_metrics=True)`（不取 `Bridge.lock`、不调用带副作用的 `Bridge.running`、逐字段容错、metrics/mic 隔离、非原子 best-effort）。

### 变更

- `Engine.runtime_status()` 每次返回动态绑定的轻量投影；`haptic_status()`/`debug_snapshot()`/`debug_input()`/`calibration_availability()` 改为薄委托，保持 legacy 键、类型（如 tuple）、默认值、中文提示与诊断包格式；投影不做二次 mic 清零，清零归生产者。
- `Engine.status` 继续作为桥接状态/警告/健康度权威，现有 126 处写入保持兼容未重构；`Engine` 内部桥接读取改走公开观察接口，`_bridge_cond` 内只复制引用而不持锁调用 Bridge，`_sync_virtual_mic`/`_sync_mic`/`_bridge_step_owned` 不再直接穿透 `bridge.backend`；`debug_metrics()` 17 键不变；`DebugState.live_snapshot()` 新增不含输出的轻量视图。
- 总览/触觉/调试/校准界面与 `ds5ctl status` 迁移到投影视图：50 ms 调试刷新用 `live()`、0.5 s 遥测用 `debug()`，校准 tick 与自动外圈只用轻量 input（不再调用 `debug_snapshot()`）；CLI `status` 输出文本逐字不变；`ui/tray.py` 未改。
- 范围不含 P0-03/P0-04 延迟预算与输出仲裁；已知问题 #11/#12/#13 未在本版修复。

### 构建与测试

- 新增 `tests/test_runtime_status.py` 等投影、Bridge 观察接口、Engine 动态绑定与 UI/CLI 迁移测试；完整测试 1262 项通过、4 项跳过。
- 基线确定性字段保持一致，`tools/ds5_benchmark.py --mode boundary --strict` 通过。

### 文档

- 新增 `docs/adr/0006-runtime-status-projection.md`，`docs/adr/README.md` 索引加入 0006；`GLOSSARY.md` 新增运行状态与运行状态投影；更新本变更记录与 `VERSION`。

## [0.3.2] - 2026-12-24

### 新增

- 新增内部共享样本时钟 `SampleClock`（`ds5/sample_clock.py`，48 kHz 单调样本位置，每次引擎启动新建；仅标准库，不读取墙钟）与显式时间线 `Timeline`（`ds5/timeline.py`，支持 `due_sample` 调度与尽快播放哨兵、半开块区间、迟到钳制/统计、容量拒绝、`clear`/会话 cutoff 与零长度块规则；由 `HapticMixer` 的锁串行访问）。
- 触觉事件支持内部样本级调度：`HapticSynth` 增加 `seek`/`render_at` 与带 `at_sample` 的事件/层入口并保持 `process(n)` 旧行为；`HapticMixer` 支持注入共享或私有 clock 与 `schedule()`（仅 Event 允许显式 `due_sample`，Layer/Control 拒绝，每块最多 2 个 Event；inbox 命令不占用时间线容量），处理 `clear`/SessionClosed 截止并输出 `sample_pos` 与时间线计数。
- `tools/baseline_measure.py` 新增确定性 `timeline` 基线段（无墙钟），覆盖 ASAP/到期调度、块边界 offset、迟到、零长度块、容量拒绝与 `clear` cutoff。

### 变更

- `Engine` 每块单点推进共享样本时钟（启用/禁用/校准保持/无 mixer/异常路径）；`_audio_io_lock` 原子保护音频 token/generation 与输出，`_audio_process_lock` 串行块处理，`_audio_loop` 显式捕获 token/clock/mixer，旧线程不会写入新输出；状态输出新增只读 `sample_pos`/`stale_blocks` 与时间线计数。已知取舍：音频重开窗口最多一个块的事件可能随旧块输出丢弃（计入 `stale_blocks`），事件不会被消费两次。
- 音频延迟常量集中到 `ds5/audio.py`（`AUDIO_LATENCY_MS=20`、`AUDIO_PROCESS_TIME_MS=10`），`measure_latency_model` 改为引用生产常量。
- 范围仍限于内部 Event 样本级调度：Layer/Control、duck/hold 保持块级；协议 wire 的 `due_sample`/welcome、蓝牙流墙钟/45 kHz 时基映射、ADR-0002 端到端延迟/补偿与 P0-03/P0-04 输出仲裁尚未实现，ADR-0002 状态保持 Proposed；已知问题 #11/#12/#13 未在本版修复。

### 构建与测试

- 新增 `tests/test_sample_clock.py`、`tests/test_timeline.py`、`tests/test_timeline_golden.py`，并补充 `HapticSynth`/`HapticMixer`/`Engine` 与 `tools/baseline_measure.py` 的时间线及 `timeline` 基线测试。
- 完整测试 1212 项通过、4 项跳过。

### 文档

- `docs/adr/0002-latency-and-clock-contract.md` 增加“实现状态（0.3.2，部分）”；`docs/adr/0005-bt-stream-pipeline-boundary.md` 补充跨时基交叉引用；`GLOSSARY.md` 新增样本时钟、时间线与到点样本；`docs/adr/README.md` 补充 `timeline` 基线说明；更新本变更记录与 `VERSION`。

## [0.3.1] - 2026-12-24

### 变更

- 蓝牙流事件状态、编解码、门控与 0x32 回退决策收拢进 `BtStreamPipeline`（`ds5/btstream.py`，ADR-0005），`BridgeBackend` 保留 transport 层；行为保持逐字节不变，已知问题 #11/#12/#13 仍作为 known-current 保留。
- `ds5/hidproto.py` 流报告构建改为纯函数 `stream_report()`/`haptics_only_report()`，显式接收序号、`common47`、`mic`、`latency` 与音频载荷，生产路径不再维护内部计数器。
- 蓝牙流测试与工具迁移到 `BtStreamPipeline` 公开 interface（`observe_block`/`reserve`/`prepare_write`/`render`/`on_write_failure` 等），`restore()`/`enqueue_opus()`/`enqueue_haptic()` 仅作为确定性测试/工具 seam。

### 构建与测试

- 新增确定性蓝牙流 golden 测试 23 项（`tests/test_bt_stream_golden.py`）、pipeline 公开接口测试（`tests/test_btstream.py`）与真实 Opus encoder 复用测试（`tests/test_btcodec.py`）。
- `tools/baseline_measure.py` 增加确定性 `stream` 段并记录 `opus_version()`；该段覆盖 0x36/0x32 报文摘要、模式转移、队列/codec 调用与计数，仅墙钟时间为信息字段。
- 完整测试 1151 项通过、4 项跳过。

### 文档

- 新增 `GLOSSARY.md` 与 `docs/adr/0005-bt-stream-pipeline-boundary.md`；同步 `docs/adr/0004-bt-downsample-quantization.md` 与路线图 `/3840` 修正，更新 ADR 基线测量说明与流报告引用；已知问题 #11/#12/#13 保留为后续修复。

## [0.3.0] - 2026-12-23

### 新增

- 新增「触觉」页：用系统音频/自己的游戏音乐体验握把触觉，提供强度增益、低频力度、细节/纹理三个宏观参数（默认值与旧版输出逐样本一致）；提供事件试听与演示序列（明确标注为合成示意，仅用于调试）。
- 新增「调试」页：实时输入测试（摇杆/扳机/按键/触摸板/IMU）、输出状态只读解码、链路与性能遥测、原始报告录制（10 秒环形上限）与诊断包导出。
- 新增 USB 有线 DualSense / DualSense Edge 摇杆校准与微调（官方原装检查、中心快速/四步校准、外圈 36 扇区 4 圈校准、12 项微调、手柄/键盘联动、L2/R2 自动找外圈、临时生效与撤销、写入保护检查、电量 ≥30% 与输入 SAVE 确认的永久保存、校准记录/恢复）。协议参考 dualshock-tools（MIT）与 GamepadTester.cn 的公开实现行为，详见 `THIRD_PARTY_NOTICES.md`。
- 配置新增 `haptic_preset`、`haptic_intensity`、`haptic_low_boost`、`haptic_detail_boost`（均带严格范围校验）。

### 文档与许可

- 更新 README 功能与校准安全说明；`THIRD_PARTY_NOTICES.md` 增加 dualshock-tools（MIT）参考说明，新增 `LICENSES/dualshock-tools-MIT.txt` 并随发布包分发。

### 构建与测试

- 新增触觉配置/混合器统计、DebugState 与诊断包、校准协议/状态机/历史存储、引擎集成等离线单元测试；完整测试套件通过（1114 项，12 项硬件/环境相关跳过）。

## [0.2.1] - 2026-12-23

### 变更

- 优化蓝牙桥接音频流省电：全部信号静音 300 ms 后停止发送 0x36 音频/触觉流（含麦克风开启场景）；仅触觉活跃且扬声器静音 2 s 后改用 142 字节 0x32 纯触觉报文（保留麦克风标志）；空闲/纯触觉期间跳过 Opus 编码并重置重采样状态；0x32 写入失败自动回退 0x36。
- 本地分析/报告文档目录 `docs/` 加入 `.gitignore`，不再被 Git 跟踪。

### 构建与测试

- 新增 0x32 纯触觉报文、静音门控（含麦克风场景）、空闲跳过编码、0x32 回退与恢复路径测试；完整测试套件共运行 1051 项，4 项硬件/环境相关用例跳过，其余全部通过。

## [0.2.0] - 2026-12-23

### 新增

- 界面增加系统配置警告徽标与首次启动引导，权限缺失、过期、未确认或依赖/驱动异常时给出明确提示与处理入口。（`34f49bd`）
- 总览页采用方案 C 摘要布局，集中呈现连接、音频、触觉、麦克风与系统状态。（`2b0b4f2`）
- 新增真实手柄与模拟基准脚本 `tools/ds5_benchmark.py`，并补充真实场景延迟、性能边界与行为边界测试。（`f308455`、`e5127a3`）
- 配置加载增加严格字段校验、数值范围收敛与非法 JSON 常量拒绝；配置保存失败时回滚内存状态。（`bd6d0d6`）
- 新增 `CHANGELOG.md`，并恢复随源码与发布包分发的 `THIRD_PARTY_NOTICES.md`。

### 变更

- 项目更名为 **DS5Hub Linux**：仓库、目录、Launcher、发布产物（`DS5Hub-Linux-<version>-<arch>`）、配置目录（`~/.config/ds5hub-linux`）、桌面入口（`dev.hpsy.DS5Hub`）与系统权限路径统一改用 `ds5hub-linux`。
- 兼容迁移：首次启动自动从旧 `~/.config/dualsense-linux/config.json` 复制配置；安装、卸载与 `setup_root.sh` 会清理旧 `dualsense-linux` 的启动器、桌面入口、图标与 udev/sudoers/service 等系统文件。
- 调整默认音频参数：扬声器前置增益 `4 → 6`，麦克风降噪强度 `0.6 → 0.3`，噪声门阈值 `-38 dB → -55 dB`。（`2b0b4f2`）
- 优化音频编解码、降噪、触觉热路径及缓冲/轮询策略，降低热路径锁竞争与开销。（`ac1ddbf`、`6c72ea9`）
- 重写 README 为单文件说明，精简安装、环境要求、使用要点、开发与许可章节；移除已过时的 `docs/` 文档。

### 修复

- 修复从父进程继承 `APPIMAGE`/`APPDIR` 导致的环境泄漏与桌面入口路径错误，并修复 sudoers 权限状态误报。（`35527f2`）
- 修复桥接期间共享 `hidraw` 关闭时机、默认输出选择与音量轮询问题。（`6c72ea9`）
- 修复 `MicBridge` 与 `MonitorTap` 并发启停及资源清理问题。（`c81666b`）
- 修复引擎停止与桥接并发生命周期问题，为退出/重启流程增加有界停止。（`bb054d4`、`5515545`）
- 修复 USB/IP 慢客户端阻塞、pacer 生命周期、协议校验、会话与并发清理问题。（`cefff87`、`9268f17`）
- 修复 UI 托盘、退出流程与系统权限集成问题，并加固核心引擎、音频与桥接稳定性。（`9d2550b`、`bd6d0d6`）
- 修复测试中的线程竞态与降噪测试输入增益基准。（`15765f3`、`0627dc5`）

### 构建与测试

- 强化 AppImage 构建校验与环境检测：校验 Ubuntu 22.04 基线（glibc 2.35 / Python 3.10），完善 AppRun 自检与构建信息校验。（`c4bd62e`、`35527f2`）
- 将 ISO pacing 韵律测试改为确定性的服务端调度时间断言，避免高负载 CI 下的墙钟竞态。
- 将 `CHANGELOG.md` 纳入 AppImage / tar.gz 的 `usr/share/doc/ds5hub-linux/` 文档目录，修复发布包内 README 的相对链接。
- 补充配置、脚本、UI 逻辑、生命周期与并发回归测试；当前测试套件共 1027 项。

## [0.1.0] - 2026-12-18

- 首个公开版本：DualSense / DualSense Edge 控制面板与工具集，包含蓝牙 USB/IP 桥接、系统音频触觉、扬声器/耳机控制、麦克风降噪、配置诊断与系统权限管理，以及 AppImage / tar.gz 发布产物。
