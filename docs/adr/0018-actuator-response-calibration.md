# ADR-0018: 执行器响应校准模型与补偿位置

- 状态：Proposed
- 日期：2026-12-24
- 关联 ADR：ADR-0001 触觉波形总线与素材播放、ADR-0004 蓝牙触觉降采样与量化、
  ADR-0006 运行状态只读投影与观察接口、
  ADR-0012 v0.4.0 验收契约/设备身份与能力模型、
  ADR-0014 触觉两层波形总线/素材播放/扬声器 cue 同步、
  ADR-0015 蓝牙高质量降采样器/延迟遥测/配置边界
- 关联路线图：P1-06 执行器响应校准
- 决策者：评审通过（critic APPROVE，v10）

## 背景与问题

- 目前没有对 DualSense/Edge 左右音圈真实频响、灵敏度、极性/相位与串扰的测量
  模型、profile 存储与补偿链路；同一波形在不同手柄/左右握把表现不同。
- 补偿位置若放在 `HapticMixer` 内会绕过 ADR-0014 的 `HapticBus` 波形路径；若
  在 BT 3 kHz 域/桥接重复应用会与降采样/虚拟 USB 冲突；若默认总是经过
  `tanh(0.95)` 限幅会破坏“默认关闭逐样本一致”的承诺。
- profile 涉及设备身份与固件指纹：必须复用 ADR-0012 的加盐身份（原始 MAC/
  serial 不落盘）与 `FirmwareSnapshot.source → usable_for_profile` 映射，不能
  把静态缓存/合成零数据当作真实固件匹配依据。
- 测量协议涉及真实音圈安全（峰值、时长、冷却、削波、断连），在无硬件条件下
  只能交付协议/schema/合成对象/外部 WAV 拟合工具与单测，不能生成或伪造硬件
  profile。

本 ADR 冻结 actuator profile schema/存储安全、48 kHz 域约束、BT 限制、限幅与
补偿输出链位置、测量协议与拟合工具边界；不声称代码已实现。

## 现状基线

- 现有 `ds5/calibrate.py` 仅覆盖手柄摇杆/扳机等校准会话与 `parse_info(0x20)`
  固件解析；没有执行器频响/极性/串扰 profile 或补偿器。
- `ds5/engine.py` 输出链当前为 DSP → `HapticMixer`（原有 `tanh` 0.95，仅
  bed）→ `_write_audio`；没有 `HapticOutputStage`/`ActuatorCompensator`。
- `ds5/haptic_mixer.py` 已有事件/层与 bed 限幅；`ds5/haptic_bus.py`（计划见
  ADR-0014）波形 knee limiter headroom 0.9。
- `ds5/btcodec.py` 旧降采样与 ADR-0015 的 quality 降采样群延迟 5.323 ms；
  BT 触觉为 3 kHz S8 64 B/32 帧 10.667 ms 节拍。
- `ds5/device_identity.py`/`ds5/capabilities.py` 为 ADR-0012 计划新增；
  `device_key` 为 32 hex、`firmware_fingerprint` 为 canonical 0x20 字段
  SHA-256（或空）；`usable_for_profile=True` 仅限 live/本地 live 缓存来源。
- 配置新增键（ADR-0015）：`haptic_compensation_enabled=False`、
  `haptic_compensation_profile='auto'`（`auto|none`）、
  `haptic_compensation_max_boost_db=6.0`（0.0..12.0）、
  `haptic_compensation_headroom_db=3.0`（0.0..12.0）、
  `haptic_compensation_allow_firmware_mismatch=False`。
- 现有测试覆盖校准协议/工作流、混音器、引擎默认路径；无 actuator profile/
  compensation/fit 测试。

## 决策

### 1. `actuator_profiles.py` schema 与存储（计划新增，仅标准库）

- 配置目录：`actuator_profiles/` 权限 `0700`；文件名 `<device_key>.json` 权限
  `0600`，原子写（临时文件+替换）；原始身份（serial/MAC/uniq）**不得**进入
  JSON 或文件名。
- schema 1 顶层字段：
  - `controller_key`（32 hex，复用 ADR-0012 `device_key`）；
  - `model`（DualSense 0x0CE6 / Edge 0x0DF2 等已知型号）；
  - `transport`（`usb`/`bt`/`bt_bridge_virtual_usb`）；
  - `firmware_fingerprint`（canonical 解析 0x20 字段的 SHA-256，或空）；
  - `profiles`：最多 8 个，`profile_id` 唯一。
- 每个 profile 字段：
  - `profile_id`、`max_boost_db` 等声明字段；
  - 每声道：`polarity ±1`、`gain_db` `[-24, 12]`、`delay_samples` `0..1024`、
    biquad ≤4（`a0=1`、系数有限、极点严格在单位圆内 `< 1 - 1e-6`）或 FIR
    ≤128（仅 USB 允许，BT 禁止）；
  - 频带：USB 20–1500 Hz；BT 20–1000 Hz；
  - 最大提升 ≤ `min(haptic_compensation_max_boost_db, profile max_boost_db,
    6 dB)` 扣除 headroom（默认 `haptic_compensation_headroom_db=3.0`，即默认
    有效上限约 3 dB）；最大衰减 ≤24 dB；
  - 不满足约束**拒绝加载，不静默 clamp**；
  - crosstalk 仅记录（`lr_db`/`rl_db` 为 `null` 或 `[-60, 0]`）；若
    `compensated=true` 拒绝并报 `unsupported_crosstalk_compensation`；
  - sensitivity 仅允许相对左右差异；`absolute_calibrated=true` 在没有外部
    校准证据时必须为 `False`（无外部校准不得声称绝对灵敏度）。
- 存储安全：
  - 单文件 ≤256 KiB；JSON 禁止 `NaN`/`Inf`（解析常量拒绝）；未知 key 拒绝；
  - 损坏/越界/解析失败：重命名为 `.corrupt`，返回空 profile + 错误原因（不
    静默使用部分数据，不删除旧文件至不可恢复）；
  - 原始身份不落盘；文件名仅 `device_key`；
  - 写入失败不覆盖旧有效文件（原子写）。
- 选择：
  - `haptic_compensation_profile='auto'` 按
    `(controller_key, model, transport, firmware_fingerprint)` **精确匹配**；
    `haptic_compensation_allow_firmware_mismatch=True` 时忽略指纹；`'none'`
    关闭补偿；
  - 0 匹配 → 旁路 + 记录 reason（`no_matching_profile`/固件未知等）；
  - >1 匹配（含同键多个 profile）→ 拒绝 `ambiguous_profile` + 旁路；
  - `haptic_compensation_enabled=False`：不加载、不 I/O；
  - 0.4.0 不提供按 `profile_id` 选择的配置/UI；`profile_id` 只用于诊断与
    多 profile 歧义检测。
- 身份/固件来源复用 ADR-0012 Stage A：
  - `device_key` 为 32 hex（加盐 HMAC-SHA256 截断）；原始标识不进入 profile；
  - `firmware_fingerprint` 仅来自 `FirmwareSnapshot.usable_for_profile=True`
    的 live/本地 live 缓存来源；`static_cache`/`synthetic`/`unknown` 视为
    固件未知，不参与精确匹配（除非 allow mismatch 且其他键匹配）；
  - `device_capabilities_enabled=False` 时仍可在 `haptic_compensation_enabled=True`
    连接生命周期生成 identity 供 profile 选择（不进入音频热路径）。

### 2. 48 kHz 域与 BT 约束

- profile 的 `delay_samples`、biquad 系数、响应频带一律定义在 **48 kHz host
  域**（补偿在 Engine 48 kHz 输出 stage 执行）；不定义 3 kHz 域系数。
- BT profile 约束（在 3 kHz S8 链路前必须有效）：
  - 仅允许 **≤2 段 biquad**；**禁止 FIR**；禁止 >1 kHz 提升；**Q ≤ 2.0**
    （禁止高 Q 窄带）；禁止串扰消除；
  - 有效校正频带 20–1000 Hz；校验 1.4–24 kHz 响应相对 1 kHz 不超过 **+0 dB**
    （防 3 kHz 下采样前高频提升混叠）；
  - 在 BT 3 kHz S8 下仅有效低频/增益/极性/相对灵敏度/低中频 biquad/粗延迟；
    高 boost/高频提升/FIR/>2 biquad/Q>2 均拒绝加载。
- USB profile：20–1500 Hz，biquad ≤4 或 FIR ≤128，其余约束同上。
- 延迟预算：profile delay `0..1024` 样本@48k（`0..21.333 ms`）；
  compensation biquad/FIR 无额外算法延迟（按状态连续）；quality downsampler
  群延迟 5.323 ms、legacy 重采样器延迟、speaker delay ring 0..200 ms 一并进入
  `ds5/latency_budget.py` 组件表并标注 `measured=False`（见 ADR-0015）。

### 3. 补偿输出链与限幅

- 不放在 `HapticMixer` 内（会绕过 HapticBus 波形）；固定 Engine
  `_process_block` 输出链：
  1. DSP → `HapticMixer`（原有 `tanh` 0.95，仅 bed）；
  2. `HapticBus`（启用时；否则 bed=mixer 输出；waveform knee 0.9，仅 active
     waveform）；
  3. `HapticOutputStage` 内 `ActuatorCompensator`（仅
     `haptic_compensation_enabled=True` 且匹配 profile 加载成功时执行）；
  4. 若补偿实际执行 → 最终 soft limiter `tanh(x / 0.95) * 0.95`；
  5. `_write_audio` → clip `[-1, 1]`。
- 逐声道处理顺序：`polarity → gain → biquad/FIR → delay`；状态跨块连续；
  profile 切换/禁用/校准 hold/音频重开重置状态。
- 旁路语义：
  - `haptic_compensation_enabled=False` 默认不加载/不执行，逐样本等于未启用；
  - 启用但无匹配/加载失败/`profile='none'`/`ambiguous_profile`/固件未知不匹配：
    **整条补偿 + 最终 limiter 旁路**，输出逐样本等于未启用；
  - 补偿块遇到 NaN/Inf：旁路该块、清状态、计 `compensation_error`，不输出
    NaN。
- 最终 limiter 说明：`tanh(x / 0.95) * 0.95` 非透明（如 0.95 输入约输出
  0.724），仅作为安全限幅；其 THD 影响在文档/测试中明确；默认/无匹配不执行。
- 失败路径：若 EventServer 失败导致 mixer 为 None 但 compensation 启用，
  Engine 创建无 inbox 的 `HapticOutputStage`，确保补偿不被绕过。
- USB/BT 分别应用对应 transport profile；虚拟 USB 使用 BT 执行器模型，不在
  bridge 重复补偿。
- `HapticOutputStage` 位置与 P1-08 顺序：`ds5/haptic_output_stage.py` 默认
  identity/no-op；P1-06 `ActuatorCompensator` 在 stage 内（compensation →
  最终 limiter）；P1-08 `HapticDelayRing` 作为 stage 末尾可选延迟（仅
  target=haptic 且 sync 启用）；Engine 仅在 stage enabled 时调用/分配。

### 4. 测量协议与拟合工具

- `tools/fit_actuator_model.py`（hardware pending；离线可测）：
  - 输入：外部 WAV（真实录制）或合成受控对象；输出 schema 1 profile；
  - 只生成 **48 kHz 域** profile（`--domain 48000` only）；遇到 3 kHz 输入
    明确报错，不伪造 3k→48k 转换；BT 3k 录制到 48k profile 的 deconvolution/
    群延迟补偿列为研究/pending；
  - 扫频：USB 20–1500 Hz / BT 20–1000 Hz，1–3 s 或步进；raised-cosine
    20–50 ms；单声道测量；安全上限：peak ≤0.12 FS、总活跃 ≤5 s、冷却 ≥30 s、
    DC=0；
  - 安全停止：peak >0.15 FS、非有限、削波、断连、异常 → 立即中止并复位；
    测量期间强制旁路补偿；失败不改/不删旧 profile；
  - 拟合：coherence 加权 + ridge/正则 + 稳定性/频带/boost/headroom/阶数约束，
    不满足约束拒绝输出；仅外部校准证据存在时才允许 absolute；
  - 无硬件时只交付 schema/合成受控对象/外部 WAV 拟合工具与单测，**不生成
    hardware profile**；
  - 现有摇杆校准协议/UI（`ds5/calibrate.py`/`calibration_workflow.py`/
    calibration UI）保持不变。
- 真机测量（至少一台 DualSense 实测频响、补偿前后对比、热/削波风险、左右握把
  盲测/IMU 等）hardware pending；不得伪造实测数据。

## 验收标准（分层）

### 离线验收（0.4.0 目标）

- [ ] `actuator_profiles.py` 仅标准库；目录 `0700`/文件 `0600`/原子写；文件名
  `<device_key>.json`；原始身份不落盘；损坏文件重命名 `.corrupt` 并返回空+
  原因；256 KiB 上限/JSON 禁 NaN/Inf/未知 key 拒绝。
- [ ] schema1/profile 校验矩阵：`profile_id` 唯一 ≤8；polarity ±1；gain_db
  `[-24,12]`；delay_samples `0..1024`；biquad ≤4/a0=1/有限/极点 `<1-1e-6`；
  FIR ≤128 仅 USB；频带 USB 20–1500/BT 20–1000；max boost
  `min(config, profile, 6) - headroom`（默认有效 3 dB）；max cut ≤24 dB；
  超限拒绝不 clamp；crosstalk 仅记录且 `compensated=true` 拒绝
  `unsupported_crosstalk_compensation`；sensitivity 相对/`absolute_calibrated`
  无外部校准必须 False。
- [ ] BT 约束：≤2 biquad、20–1000 Hz、禁止 FIR/>1 kHz 提升/Q>2/串扰；
  1.4–24 kHz 响应相对 1 kHz ≤ +0 dB；quality/legacy 组合测试；高 boost/高频
  提升/FIR/>2 biquad/Q>2 拒绝。
- [ ] 选择：`(controller_key, model, transport, firmware_fingerprint)` 精确
  匹配；allow mismatch 忽略指纹；0 匹配旁路+reason；>1 匹配
  `ambiguous_profile` 旁路；`profile='none'` 关闭；disabled 不加载/不 I/O；
  `device_capabilities_enabled=False` 仍可生成 identity 供匹配；静态缓存/
  合成固件 `usable_for_profile=False` 不参与精确匹配。
- [ ] 输出链顺序测试：mixer→bus→compensator→最终 limiter→`_write_audio`
  clip；默认 disabled 逐样本不变；启用无匹配/加载失败/禁用 profile 整条旁路
  逐样本等于未启用；启用匹配触发 limiter；NaN/Inf 旁路该块清状态计
  `compensation_error`；状态跨块连续、切换/禁用/校准 hold/音频重开重置；
  EventServer 失败无 inbox 仍执行 stage；USB/BT/虚拟 USB（BT 模型）不重复
  补偿；`HapticOutputStage` 默认 no-op/仅在 enabled 时调用。
- [ ] `fit_actuator_model.py`：`--domain 48000` only、3k 输入显式报错；合成
  受控对象/外部 WAV 拟合单测；扫频/安全上限/中止复位/测量强制旁路/失败不改
  旧 profile/coherence+正则+约束/absolute 条件；不生成 hardware profile；
  现有摇杆校准协议/UI 不变。
- [ ] `latency_budget.py` 包含 profile delay/quality 5.323 ms/legacy resampler/
  speaker delay ring 组件并标注 `measured=False`；旧默认路径/测试/baseline 无
  回归。

### 真机验收（hardware pending，0.4.0 不勾选）

- [ ] 至少一台 DualSense 实测频响与补偿前后对比数据（左右握把、极性/相位/
  灵敏度/串扰记录），达到评审阈值。
- [ ] 补偿后左右/不同设备一致性、热/削波/过热风险评估；实际素材听感与长期
  稳定性。
- [ ] 真实 BT 3 kHz S8 链路下 profile 效果确认与 3k 录制到 48k profile 的
  反卷积/群延迟补偿研究结论（pending）。
- [ ] 真实手柄执行测量协议（安全上限、冷却、断连/异常中止、peak 阈值）与
  `fit_actuator_model.py` 生成 profile 的可用性验证。

## 迁移与回退

- 所有补偿相关配置默认关闭（`haptic_compensation_enabled=False`、
  `haptic_compensation_profile='auto'`）；默认不加载/不 I/O/不分配
  `HapticOutputStage`，保持 v0.3.8 逐样本输出。
- profile 存储为新增目录，无旧数据迁移；损坏/不兼容文件隔离为 `.corrupt`，
  不自动修正旧系数。
- 回退：关闭配置即恢复未补偿路径；`profile='none'` 显式关闭；不改变
  `HapticMixer`/`HapticBus`/降采样/扬声器路径的默认行为。
- 现有摇杆校准协议/UI/工作流保持不变；独立执行器校准工具/CLI 后续接入需
  另立增量路径，不混入已有校准会话。

## 风险与未验证项

- 控制器音圈真实频响、热/削波边界、左右一致性与串扰未实测；所有阈值与
  补偿效果均需真机验证。
- 最终 `tanh(0.95)` 限幅非透明并引入 THD；补偿启用时可能改变听感/电平，
  需真机对比确认收益大于失真代价。
- 3 kHz BT 链路下 profile 有效频带/Q/boost 限制严格，可能限制校正能力；
  3k 录制到 48k profile 的转换未解决。
- profile 与 firmware_fingerprint 强绑定：固件更新/静态缓存/合成来源不可用
  会导致无匹配旁路，需真机确认体验与提示文案。
- 无硬件时不能生成 hardware profile；拟合工具仅用合成/外部 WAV 验证，真实
  测量噪声/时钟漂移/断连鲁棒性未知。
- ADR 状态保持 Proposed；实现推进后需按 Wave 评审并在真机验收完成后更新。

## 参考

- `ds5/calibrate.py`（`parse_info`、校准会话）、`ds5/calibration_workflow.py`、
  `ds5/engine.py`（`_process_block`、`_write_audio`）、`ds5/haptic_mixer.py`、
  `ds5/btcodec.py`、`ds5/hidproto.py`、`ds5/config.py`
- 计划新增：`ds5/actuator_profiles.py`、`ds5/actuator_compensation.py`、
  `ds5/haptic_output_stage.py`、`tools/fit_actuator_model.py`；
  `ds5/latency_budget.py`
- `docs/adr/0001-haptic-waveform-bus.md`、
  `docs/adr/0004-bt-downsample-quantization.md`、
  `docs/adr/0012-v040-offline-acceptance-device-identity-capabilities.md`、
  `docs/adr/0014-haptic-bus-waveform-assets-speaker-sync.md`、
  `docs/adr/0015-quality-bt-downsampler-latency-telemetry-config.md`
- `docs/roadmap-issues.md`（P1-06、P1-05、P1-08）

## 实现状态（0.3.13，P1-06 离线部分）

- **实际新增文件**：`ds5/actuator_profiles.py`、
  `ds5/actuator_compensation.py`、`ds5/haptic_output_stage.py`、
  `tools/fit_actuator_model.py`；测试
  `tests/test_actuator_profiles.py`、`tests/test_actuator_compensation.py`、
  `tests/test_haptic_output_stage.py`、`tests/test_fit_actuator_model.py`、
  `tests/test_wave4_output_stage_integration.py`（另涉及
  `tests/test_worst_case_perf.py` 的最大补偿 profile 全 opt-in 场景）。

- **schema1 与 provenance（冻结）**：
  - schema1 必有 `provenance` 对象，键集合精确固定为
    `{kind, absolute_calibrated, research_pending}`；`kind ∈
    {'synthetic', 'external_wav'}`，后两者严格 bool；未知 key/缺失/类型错误
    拒绝（`unknown_field`/`missing_field`/`invalid_provenance_kind`/
    `invalid_boolean`）。
  - 0.4.0 external evidence fail-closed：`ProfileStore.load/save` 与
    `select_profile` 默认 `external_evidence=False`；
    `provenance.absolute_calibrated=True`（或 profile/sensitivity
    `absolute_calibrated=True`）无外部证据时拒绝
    `absolute_calibration_requires_external_evidence`（profile 与 provenance
    不一致报 `absolute_calibration_unsupported`）；仅显式传
    `external_evidence=True` 才放行，而 0.4.0 无证据来源，默认路径始终拒绝。
  - `fit_actuator_model.py --external-evidence` 与
    `fit_document(external_evidence=True)` 返回
    `external_evidence_not_supported` 且不写输出；正常拟合输出
    `provenance.absolute_calibrated=false`、
    `sensitivity.absolute_calibrated=false`；BT/虚拟 USB 拟合
    `provenance.research_pending=True`。

- **transport 匹配与 fit（冻结）**：
  - identity `usb` 仅匹配 profile `usb`；identity `bt` 仅匹配 profile `bt`；
    identity `bt_bridge_virtual_usb` 匹配 `{bt, bt_bridge_virtual_usb}`
    （同时存在两个候选仍按 `ambiguous_profile` 拒绝，不自动选一）；profile
    `bt_bridge_virtual_usb` 不被 identity `bt` 接受。
  - `tools/fit_actuator_model.py --transport usb|bt|bt_bridge_virtual_usb`
    （默认 `usb`）；扫频频带 USB 20–1500 Hz、BT/virtual 20–1000 Hz；BT 类
    （含 virtual）`research_pending=True`、biquad ≤2、禁 FIR；USB biquad
    ≤4、FIR ≤128。
  - 仅 48 kHz host 域（`--domain 48000`；3 kHz/其他值显式报错，不做
    3k→48k 转换）；扫频 1–3 s、raised-cosine 20–50 ms、peak ≤0.12 FS、
    abort >0.15 FS、总活跃 ≤5 s、冷却 ≥30 s、DC=0；测量期间强制旁路补偿；
    失败不改/不删旧 profile。

- **频响校验与 BT Q/headroom（冻结）**：
  - 全频带 20 Hz–Nyquist 密集网格（1025 点 log + 10 Hz 线性 + 关键频点），
    并叠加每个 biquad 极/零点邻域按 `1-r` 缩放的双向扫描（跨度
    `24×(1-r)`，64 步）防止窄峰/陷波漏检。
  - 每声道全频带最大提升 ≤ `min(config max_boost, profile max_boost, 6 dB)
    - headroom`，最大衰减 ≤ `min(24 dB, profile max_cut)`；配置
    `max_boost_db`/`headroom_db` 与 profile `max_boost_db` 均在 `[0,12]`
    严格校验，越界拒绝不 clamp；超限以 `boost_exceeds_limit`/
    `cut_exceeds_limit` 拒绝。
  - BT（含 virtual）：≤2 biquad、无 FIR、1 kHz 以上响应 ≤0 dB（+0.01 dB
    容差）且 ≥1.4 kHz 相对 1 kHz ≤ +0 dB；Q 始终从分母系数推导，>2.0
    拒绝 `bt_q_exceeds_limit`；若自报 `q` 与推导不一致按容差
    `max(0.05, 0.20×max)` 拒绝 `bt_q_mismatch`，不能用自报 Q 绕过。

- **存储安全与原子写（冻结）**：
  - 目录 `actuator_profiles/` 0700（owner=euid 校验，非 0700 则 fchmod）；
    文件 `<device_key>.json`（device_key 32 lowercase hex）0600；单文件
    ≤256 KiB；JSON 禁 NaN/Inf/重复 key、未知 key；损坏/越界/非法权限隔离
    为 `.corrupt[.N]` 并返回空结果+原因，不部分加载；原始身份不落盘。
  - 保存：目录 fd 相对操作（`dir_fd`）、临时文件
    `O_CREAT|O_EXCL|O_NOFOLLOW`（0600）、`fchmod(fd, 0600)`、写满、
    `fsync(fd)`、`os.replace(tmp, target, src_dir_fd=dir_fd,
    dst_dir_fd=dir_fd)`；失败清理临时文件且不覆盖旧有效文件。
  - 加载：`stat`/打开后 `fstat` 校验 regular、owner=euid、mode **精确
    `0600`**（严格权限；非 0600 按 `unsafe_permissions` 隔离）；读后再次
    校验 dev/ino/size/字节数一致；符号链接隔离不跟随。

- **外部 WAV 输入（fit 与探针，冻结）**：
  - fit 外部 WAV：单次 `O_NOFOLLOW` 打开（`O_CLOEXEC`），`fstat` 校验
    regular 且 ≤64 MiB；有界分块读取并核对读后 dev/ino/size/mtime 未变；
    时长/帧数 ≤5 s；复用 `ds5/wav_asset.py` 严格 RIFF/WAVE 解析（mono
    48 kHz、PCM16/24/32/float32），拒绝 3 kHz/其他采样率与多声道；float
    非有限或幅值 >1.0 拒绝（`non_finite`/`out_of_range`）；失败不写输出。
  - `tools/haptic_probe.py --offline` 采用 `O_NOFOLLOW|O_NONBLOCK` 单次
    打开、fstat regular、≤64 MiB 有界读取、≤30 s/帧数上限、尾部渲染块/帧
    硬上限与确定性 JSON 摘要；错误退出码 2/3/4 固定。

- **测试与范围（0.3.13）**：
  - 测试覆盖 schema/provenance/极零邻域窄峰/自报 Q/headroom/权限/原子写/
    隔离/transport 匹配/fit 合成与外部 WAV/external evidence fail-closed/
    顶层不导入 NumPy；`tests/test_wave4_output_stage_integration.py` 覆盖
    Engine 输出链位置、limiter 仅 applied、NaN bypass、无 inbox、virtual
    USB BT 模型、晚到 profile 保留 delay ring、hold/disabled/reopen 重置、
    generation/stale 隔离与 deferred cleanup。
  - 全量 unittest **2379 tests OK（skipped=5）**；`git diff --check` 通过；
    原验收 checkbox 保持 `[ ]`；真机频响/补偿前后对比/热/削波/左右一致性、
    真实 BT 3 kHz 链路与 3k→48k 反卷积/群延迟补偿研究、真实手柄测量协议
    验证仍 pending；**未生成 hardware profile**；本 ADR 状态保持 Proposed。

## 实现状态（0.4.0，Wave5 最终状态）

- **离线完成（0.3.13）**：P1-06 执行器 profile schema/存储/选择/补偿器/
  输出 stage/`fit_actuator_model.py` 已实现；默认
  `haptic_compensation_enabled=False`，不加载/不执行，无匹配/禁用/失败
  逐样本旁路；**未生成 hardware profile**，现有摇杆校准协议/UI 不变；
  Wave5 只读审计确认无默认路径/旧配置/旧 RuntimeStatus/Bridge schema 回归。
- **external evidence fail-closed**：0.4.0 无外部校准证据来源，
  `ProfileStore.load/save` 与 `select_profile` 默认拒绝
  `absolute_calibrated=true`（`absolute_calibration_requires_external_evidence`），
  `fit_actuator_model.py --external-evidence` 返回
  `external_evidence_not_supported` 且不写输出。
- **延期/研究 pending**：BT 3 kHz 录制到 48 kHz profile 的反卷积/群延迟
  补偿；完整外部校准证据链路。
- **真机 pending（0.4.0 不勾选）**：至少一台 DualSense 实测频响与补偿前后
  对比、左右/不同设备一致性与评审阈值、热/削波/过热风险、真实素材听感与
  长期稳定性、真实 BT 3 kHz S8 链路下 profile 效果、真实手柄测量协议与
  生成的 profile 可用性；原验收 checkbox 保持 `[ ]`。
- **状态**：本 ADR 保持 Proposed；0.4.0 = offline foundation + opt-in，
  不是 issue-complete。

## 勘误（v0.5.0）

- 原摇杆校准协议/UI（`ds5/calibrate.py`、`calibration_workflow.py`、
  `ui/calibration_window.py` 等）已于 v0.5.0 移除；本 ADR 的执行器响应校准与
  补偿实现不受影响。
