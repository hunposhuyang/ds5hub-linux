# ADR-0011: 触觉 DSP 配置原地热重配置

- 状态：Proposed
- 日期：2026-12-24
- 关联 ADR：ADR-0001 触觉波形总线与素材播放、ADR-0002 延迟预算与样本时钟契约、
  ADR-0003 输出调度与来源仲裁、ADR-0005 蓝牙音频/触觉流边界与所有权
- 关联路线图：P0-01 全带宽触觉波形直通（本决策不实现 P0-01，仅保证触觉 DSP
  配置热更新与未来波形总线/Source 兼容；不修改 `docs/roadmap-issues.md`）
- 决策者：待评审

## 背景与问题

触觉 DSP 的配置（`haptic_preset`、`haptic_intensity`、`haptic_low_boost`、
`haptic_detail_boost`）此前只能在重建 `HapticEngine` 时生效：

- `Engine._maybe_refresh_dsp_profile()` 检测到配置签名变化后，总是用
  `resolve_from_config()` 新建 `HapticEngine` 并替换现有对象。重建会清空
  左右 STFT 缓冲、持续底噪跟踪 `H`、频谱通量历史 `prev_log`/`flux_hist`、
  onset `enhance`/`lock`、各频段包络 `env`、AutoGain 的 5 s 历史与增益、
  载波相位 `phase`、上一块幅度 `prev_amp_*`、右声道反相偏移 `right_phase`
  以及空闲标志 `_idle`，调参瞬间可能出现电平/相位跳变，并让自动增益重新
  收敛。
- `_make_dsp()` 先后两次读取四个配置键（先 `resolve_from_config` 再
  `config_signature`），并发配置更新时可能生成“前一代 profile + 后一代签名”
  的组合，导致该次变化被漏掉或重复刷新。
- `HapticEngine.__init__()` 没有完整的 profile schema 校验：`output_gain`
  非法时静默回退到 `1.0`，但对其他字段或频段结构的错误缺少明确边界；
  一旦对配置 profile 做强校验，`_boost_gain_db()` 对极小正 boost 生成的
  频段增益可能低于合法下限 `-240 dB`，使原本可用的配置构造失败。
- 缺少“原地更新失败时状态不变”的原子契约：非法 profile、频段结构不兼容、
  等价重复配置等场景需要可预测的结果，而不是部分更新或静默重建。

本决策只收敛 **DSP profile 的校验、原地热重配置、同源配置快照与引擎刷新/
回退边界**；不改变 DSP 算法、默认 profile 输出、事件/混音、USB/IP、蓝牙流、
输出仲裁、运行状态投影或 UI，也不实现路线图 P0-01 波形总线/Source。

## 现状基线

- `ds5/haptic_profiles.py`（0.3.7）：`BASE_GRIP_PROFILE` 为默认三频段配置
  （`bands` 为 120–2000/2000–4200/4200–11000 Hz，载波 65/115/165 Hz，
  `output_gain=1.0`）；`resolve_profile()` 将强度钳制到 `[0, 1.5]`、boost
  钳制到 `[0, 2]`，非法宏输入回退默认值；`config_signature()` 对 preset
  回退 `'default'`、对有限数值保留原值不钳制；`resolve_from_config()` 与
  `config_signature()` 各自独立读取四个键；没有 `validate_profile`；采样率
  常量 `RATE = 48000` 只定义在 `ds5/dsp.py`。
- `ds5/dsp.py`（0.3.7）：`HOP=480`（10 ms）、`NFFT=1024`、`RATE=48000`；
  `HapticEngine(profile=None)` 只做浅拷贝 `dict(profile)`，`bands` 列表及
  左右 `SideAnalyzer`/`BandMapper` 共享引用，未与调用方隔离；`output_gain`
  非有限或为负时静默改为 `1.0`，没有其他 schema 校验；`process()` 在
  `tanh` 输出后直接乘以标量 `output_gain`（非 `1.0` 时），没有增益平滑。
- `ds5/engine.py`（0.3.7）：`_make_dsp()` 先解析 profile 再单独取签名后
  构造 `HapticEngine`；`_maybe_refresh_dsp_profile()` 比较
  `config_signature()` 后解析并重建引擎，没有原地更新分支。
- 现有测试覆盖默认 profile、宏参数钳制、配置签名与 UI/引擎集成，但没有
  `reconfigure` 的状态保留、失败矩阵、输出增益 ramp、载波相位连续、Engine
  同源快照或回退路径测试。
- 现状 DSP 基线（`./.venv/bin/python3 tools/baseline_measure.py --section
  dsp`，0.3.7 树/numpy 2.5.5，120 块）：`output_rms=0.009143`、
  `output_peak_max=0.023211`，能量占比 `lt_120hz=0.8197`、
  `120_340hz=0.139322`、`340_800hz=0.023177`、`800_1500hz=0.00841`、
  `gt_1500hz=0.009391`；`profile_bands` 为默认三频段，
  `profile_carriers_hz=[65, 115, 165]`。重构前后该确定性段需保持一致。

## 决策

采用**原地热重配置**作为 `HapticEngine` 的 profile 切换契约：配置仍由
`ds5/haptic_profiles.py` 统一解析与校验，`HapticEngine.reconfigure(profile)`
在频段数一致时原地更新分析/载波参数并保留可连续运行的状态；`Engine` 使用
一次性同源快照读取配置，按结果保持对象、回退重建或保留旧引擎，且不引入新锁。

### profile 校验 schema 与单源常量

- `ds5/haptic_profiles.py` 保持仅标准库（不导入 NumPy/SciPy/dsp），新增
  `RATE = 48000` 作为采样率单源，`ds5/dsp.py` 从该模块导入 `RATE`；
  新增 `validate_profile(profile)`，输入必须是 `Mapping`，未知键拒绝，
  缺失必填键拒绝，所有问题抛 `ValueError` 且不修改调用方数据。
- 校验通过后返回归一化深拷贝：所有标量为 `float`，`bands` 为新建的
  `list[tuple]`，并始终包含 `output_gain`。字段范围如下（数值必须为非
  `bool` 的 `int`/`float` 且有限）：

  | 字段 | 必填 | 范围/结构 |
  |---|---|---|
  | `floor_pct` | 是 | `[0.1, 100]` |
  | `floor_ms` | 是 | `[1, 60000]` |
  | `span_hz` | 是 | `[1, 2000]` |
  | `mask_floor` | 是 | `[0, 1]` |
  | `onset` | 是 | `[1e-3, 1000]` |
  | `accent_db` | 是 | `[-120, 120]` |
  | `bands` | 是 | `list`/`tuple`，1–8 项，每项 6 元组 |
  | `output_gain` | 否 | 缺省 `1.0`；显式值 `[0, 4]`，非法拒绝 |

- 每个 band 必须为长度 6 的 `list`/`tuple`，元素依次为 `lo`、`hi`、
  `thr_db`、`gdb`、`release_ms`、`carrier`：`lo >= 0`、`lo < hi <= RATE/2`、
  `thr_db ∈ [-200, 0]`、`gdb ∈ [-240, 120]`、`release_ms ∈ [1, 60000]`、
  `carrier ∈ [1, RATE/2)`。非有限值、布尔值、字符串、`None`、越界值、
  错误容器或错误项数均抛 `ValueError`。
- `HapticEngine.__init__()` 与 `reconfigure()` 共用 `validate_profile`；直接
  传入非法 profile 构造抛出 `ValueError`（比旧版静默回退 `output_gain`
  更严格），构造得到独立的 `profile`、左右 `gl.p`/`gr.p` 与
  `ml.bands`/`mr.bands` 副本，避免调用方或左右声道互相污染。
- `_boost_gain_db()` 将结果钳制到频段合法范围 `[-240, 120]`，修复极小正
  boost 乘数（如 `1e-20`）生成低于 `-240 dB` 的非法 `gdb` 的问题；旧
  `resolve_profile()`/`resolve_from_config()`/`config_signature()` 的默认
  取值、宏钳制、默认回退与签名口径保持不变（仅上述极端 boost 结果被钳制
  到合法范围）。
- 新增 `resolve_from_config_snapshot(config)`：一次读取
  `haptic_preset`/`haptic_intensity`/`haptic_low_boost`/
  `haptic_detail_boost` 四个键一次，返回 `(profile, signature)`；profile 按
  `resolve_profile()` 的钳制语义计算，signature 按旧 `config_signature()`
  的原始有限数值（不钳制）口径计算，两者来自同一组观测值，不会混用两代
  profile/signature 对。

### HapticEngine.reconfigure 失败矩阵

`HapticEngine.reconfigure(profile) -> bool` 不获取内部锁；调用方负责与
`process()` 串行化（`Engine` 在 `_audio_process_lock` 内调用）。结果矩阵：

- 非 `Mapping`、未知或缺失键、类型/有限性/范围非法、`bands` 结构非法：
  抛 `ValueError`，无任何状态变化。
- 合法 profile，但 band 数与当前载波数不同：返回 `False`，无任何状态变化。
- 合法 profile，归一化后等于当前 `profile`（含 `int`/`float` 归一化与
  省略 `output_gain` 等价显式 `1.0`）：返回 `True`，no-op；不重建、不改
  参数、不改增益当前值。
- 合法 profile，band 数相同且与当前不同：返回 `True`；先完成全部替代参数
  计算，再一次性提交；保留分析状态，更新 `profile` 与输出增益目标，当前
  增益保留到下一有效块平滑。

失败路径（`ValueError`、结构不兼容 `False`）均在修改状态前返回；兼容路径
在提交前构建左右 side 参数、左右 mapper 参数与新载波表，避免半更新。

### 状态保留与更新矩阵

`reconfigure()` 成功后，对象身份与缓冲保持不变，仅替换与新 profile 对应的
派生参数：

- 保留对象身份与数值：`sl_fft`/`sr_fft` 及其 `buf`、`_wbuf`、`win`、
  `_zero_mag`、`_tail_hops`；`gl`/`gr` 的 `H`、`prev_log`、`flux_hist`、
  `enhance`、`lock`、`_zero_spec`（持续底噪、频谱通量与 onset 连续）；
  `ml`/`mr` 的 `env`、`_zeros`（频段包络不清零，下一块按新 `rel`
  衰减/更新）；`agc` 的 `hist`、`gain_db`、`_buf`、`_idx`、`_count`、
  `_dirty`、`_peak`、`_gain` 及配置（AutoGain 历史与增益不重置）；
  `phase`、`prev_amp_l`、`prev_amp_r`、`right_phase`、`_frac`、`_z_hop`、
  `_zero_zeros`、`_idle`（相位、幅度 ramp 基底、空闲状态与常量缓冲连续）。
- 暂保留：`_output_gain_current` 旧值，下一有效 `process()` 块平滑到目标。
- 更新：`gl.p`/`gr.p` 为各自独立的归一化副本，连同 `rise`、`fall`、`span`
  重算；`ml.bands`/`ml.idx`/`ml.rel` 与 `mr.*` 为独立新列表/数组
  （频段边界、bin 索引与 release 系数）；`carriers`、`_phases_base`、
  `_dphase` 按新载波频率重算（`_phases_base[:, 0]` 仍为 0）；`profile`、
  `output_gain`、`_output_gain_target` 更新为新归一化 profile 与增益目标。
  `output_gain` 为对外可读目标值（应视为只读），直接赋值不生效；改值用
  `reconfigure()`。

### 平滑、相位连续与频段复用

- **输出增益**：`process()` 开始时读取目标与当前值。若两者不同，下一有效
  输出块使用保留的 `_frac[0]` 一维 smoothstep（3t²−2t³，覆盖一个
  `HOP=480` 样本即 10 ms）在块内从旧值过渡到新目标，输出保持 `(HOP,)`
  `float32` 并钳制到 `[-1, 1]`，块末将当前值提交为目标；后续块回到旧标量
  路径（目标为 `1.0` 不乘，否则乘目标并钳制）。构造时
  `_output_gain_current = output_gain`，没有启动 ramp，因此初始非 `1.0`
  增益与旧实现逐样本一致。
- **空闲快速路径**：输入峰值 `< 1e-8` 且已空闲/可判定空闲时仍返回共享
  零缓冲，并同步 `_output_gain_current = gain_target`；恢复有声后直接使用
  新目标标量，不从静音中插值。
- **载波相位连续**：保留 `phase`、`prev_amp_l/r` 与 `right_phase`，仅更新
  `carriers`、`_phases_base`、`_dphase`；因新相位表第 0 个样本为 0，切换后
  首样本沿用旧相位累加值，不产生相位跳变；右声道反相偏移表保持不变。
- **频段与幅度复用**：要求 band 数一致以复用现有载波槽位与数组形状；
  保留各频段包络 `env`，下一 hop 以新 `idx`/`bands`/`rel` 更新，攻击仍为
  每 hop 立即响应、释放按新 release 系数衰减；幅度插值继续复用保留的
  `_frac` 与 `prev_amp_l/r`，不重建 `BandMapper`/`SideAnalyzer` 对象。

### Engine 同源快照与刷新/回退矩阵

- `Engine._make_dsp()` 先调用一次
  `haptic_profiles.resolve_from_config_snapshot(self.config)` 得到同源的
  `(profile, sig)`，构造 `HapticEngine(profile)` 成功后才同时提交
  `self._engine` 与 `self._profile_signature`；快照或构造任何异常记录
  warning 并返回，保留旧引擎与旧签名（初始无引擎时保持 `None`）。
- `Engine._maybe_refresh_dsp_profile()` 在 `_process_block()` 的
  `_audio_process_lock` 内、仅在触觉启用且未处于校准 hold 时调用；行为：

  - `_engine is None`：调用 `_make_dsp()`（失败保持无引擎/旧签名）。
  - 廉价 `config_signature(self.config)` 等于当前签名：直接返回，不读快照。
  - 签名变化，读取 `resolve_from_config_snapshot` 异常：记录 warning，
    保留旧引擎与旧签名，后续块重试。
  - 快照得到 `sig2` 且 `sig2 == _profile_signature`：直接返回（覆盖并发/
    交错读取导致的陈旧变化）。
  - 可调用 `reconfigure` 返回 `True`：保持同一对象，仅提交
    `_profile_signature = sig2`。
  - `reconfigure` 返回 `False`：用新 profile 重建 `HapticEngine`；成功则
    替换并提交 `sig2`（分析状态丢失），失败则保留旧引擎与旧签名。
  - `reconfigure` 抛 `ValueError`：不重建，保留旧引擎；记录一次 warning
    并提交 `sig2`，避免每个音频块重复快照/告警，直到配置再次变化。
  - 无 `reconfigure` 或属性不可调用（如测试 FakeDsp）：走重建分支；成功
    替换并提交，失败保留旧引擎与旧签名。
  - 触觉被禁用或 `_calibration_hold`：该块输出静音并跳过刷新；禁用解除/
    hold 清除后的首个有效块应用待生效配置。

- 重建构造失败（含构造抛出的 `ValueError`）记录 warning，保留旧引擎与
  旧签名；`reconfigure` 抛出的非 `ValueError` 异常不被吞掉，沿用
  `_process_block()` 既有失败路径（清理 mixer、按时钟推进、重新抛出）。
- 配置快照的四个键仍是逐个 `config.get()` 读取；`profile` 与 `signature`
  保证来自同一组观测值，但并发写入可能发生在四次读取之间，此时下一块会因
  廉价签名与当前签名不同而再次读取并收敛到最新配置，不会提交来自两代的
  profile/signature 组合；测试覆盖了读取中途翻转与下一块收敛。
- `_process_block()` 的锁范围、混音、禁用/校准静音、时钟推进与
  `Engine.status` schema 不变；`Engine._apply`、UI 与
  `runtime_status()` 投影均不改，不新增配置键。
- 线程模型：不新增任何锁。`reconfigure()` 由调用方串行化，`Engine` 的
  刷新与 `process()` 同在既有 `_audio_process_lock` 内执行；普通 UI/状态
  读取路径不变。

### 与波形总线/Source 及未实现路线图项的关系

- 本决策不实现路线图 P0-01：不新增 48 kHz PCM/素材直通路径、统一波形
  样本格式、波形总线或 Source 接口，不修改 USB 4 声道或蓝牙 `0x32/0x36`
  输出，也不新增特性开关。
- 兼容性约定：未来若按 ADR-0001 把现有音频 DSP 适配为波形总线上的一个
  Source，应保留 `HapticEngine` 的 profile 校验 schema、失败无副作用、
  原地重配置状态保留与 Engine 回退语义；当前不引入额外抽象层。
- ADR-0002 的样本时钟/HOP 10 ms 契约、ADR-0003 的输出仲裁边界与
  ADR-0005 的蓝牙流所有权不因本决策改变；未修改 `docs/roadmap-issues.md`。

## 候选方案（未采用）

- **配置变化时继续整体重建 `HapticEngine`**：实现简单，但每次调参都会丢失
  STFT、底噪、频谱通量、包络与 AutoGain 5 s 历史并重置相位，调参瞬间跳变
  且自动增益重新收敛；仅在 band 数不兼容时保留为回退路径。
- **在构造/重建路径外做交叉淡化或并行新旧引擎混合**：需要额外混音与延迟
  对齐、可能引入双份 DSP 开销和资源生命周期管理，对本次“保留已有状态”
  目标收益有限；改为保留状态 + 单块增益 smoothstep 与相位连续。
- **只在校验配置层做钳制，不向直接调用方暴露严格校验**：无法保护直接构造
  `HapticEngine` 或调用 `reconfigure` 的代码，非法 profile 仍会静默使用
  错误参数；改为 `validate_profile` 共用并让非法输入抛 `ValueError`。
- **在 `HapticEngine` 内部加锁保护 `reconfigure()`/`process()`**：会在
  10 ms 热路径上引入额外锁与潜在死锁/优先级问题，且实际调用方 Engine 已
  持有 `_audio_process_lock`；保留无内部锁、由调用方串行化的契约。
- **本次一并实现 P0-01 波形总线/Source 或 P0-04 仲裁**：与本决策目标
  （profile 热更新与状态保持）无关，影响面过大；仅记录未来兼容约定。

## 实现状态与迁移结果（0.3.8）

- 已按本决策落地（`00472d8`）：`ds5/haptic_profiles.py` 新增
  `RATE`、`validate_profile`、`resolve_from_config_snapshot` 与 boost 钳制；
  `ds5/dsp.py` 改为校验/归一化构造并新增 `reconfigure`、共享参数辅助与
  1-HOP 输出增益平滑；`ds5/engine.py` 改为同源快照、原子提交与
  原地/重建/保留旧引擎回退矩阵。
- 测试：新增 `tests/test_dsp_reconfigure.py`（19 项）并扩展
  `tests/test_haptic_profiles.py`（新增 8 项）、
  `tests/test_engine_debug_studio.py`（新增 14 项）与
  `tests/test_baseline_measure.py`（新增 1 项），覆盖 schema 校验边界、
  snapshot 同源/交错读取、构造与 reconfigure 失败矩阵、状态保留/更新矩阵、
  增益 ramp、载波相位连续、空闲快速路径、FakeDsp 回退、禁用/校准 hold
  延迟刷新、极小 boost 构造与 HEAD golden 逐样本一致。
- 验证：完整 unittest 运行 1532 项，OK；本环境跳过 12 项均为环境相关
  （硬件/ALSA 4 项；无 PyGObject/显示环境另 8 项托盘测试）。baseline DSP
  确定性字段与改造前一致（`output_rms=0.009143`、
  `output_peak_max=0.023211`、各频段能量与默认 profile/carriers 不变）；
  `tools/ds5_benchmark.py --mode boundary --strict` 与 `--mode performance
  --strict` 通过。
- 行为保持：默认 profile 与默认输出逐样本不变，初始非 `1.0` 增益无启动
  ramp，空闲静音门控与恢复行为不变，零输入路径仍返回共享零缓冲；合法
  配置的宏参数钳制/签名口径与旧 API 兼容；未改算法、默认 profile、UI、
  P0-01/P0-04 或其他模块。
- 已记录的边界：非法 profile 直接构造现在抛 `ValueError`（旧行为会静默
  回退 `output_gain`）；band 数不兼容时 Engine 回退重建会丢失分析状态；
  ADR 状态保持 Proposed，等待评审。

## 验收标准（可测量）

- [ ] `validate_profile` 对非 `Mapping`、未知/缺失键、布尔/字符串/`None`/
  非有限/越界值、`bands` 空/超 8 项/非 6 元组/非法 bin 边界与载波范围全部
  抛 `ValueError`；最小/最大合法边界值通过；返回值与输入无共享可变容器；
  `haptic_profiles` 导入不引入 NumPy/SciPy/dsp，`RATE` 与 `dsp.RATE`
  为同一来源的 48000。
- [ ] `resolve_from_config_snapshot` 每个配置键只读取一次；profile 仍按
  `resolve_profile` 钳制、signature 与 `config_signature` 完全一致；
  越界配置的签名匹配、交错读取后下一块收敛且不混用两代 profile/签名；
  极小正 boost 生成的 profile 可通过校验并被 Engine 成功构造；旧
  `resolve_profile`/`resolve_from_config`/`config_signature` 语义保持。
- [ ] `HapticEngine` 非法 profile 构造抛 `ValueError` 且不修改输入；
  `profile`、左右 `gl/gr.p` 与 `ml/mr.bands` 为独立副本；初始增益无启动
  ramp；默认/非 `1.0` 增益/空闲恢复 golden 与改造前 HEAD 逐样本一致。
- [ ] `reconfigure` 失败矩阵：非法 profile 抛 `ValueError` 无副作用、
  结构不兼容返回 `False` 无副作用、等价配置返回 `True` no-op 且重复调用
  逐样本幂等、兼容配置原子提交并返回 `True`；状态保留矩阵的身份与数值
  断言、更新矩阵参数断言、输出增益 ramp 的形状/dtype/端点/下一块标量路径、
  空闲快速路径同步与新增益恢复、载波相位连续性、频段 release 更新均有测试。
- [ ] `Engine._make_dsp` 同源快照且构造成功后才提交 engine 与签名；失败
  保留旧值；`_maybe_refresh_dsp_profile` 对 `_engine is None`、签名早退、
  快照异常、陈旧 `sig2`、True、False 重建、`ValueError` 单次告警/更新签名、
  无 `reconfigure` 回退重建、重建异常、禁用/校准 hold 延迟刷新全部符合
  矩阵；`status` 与 `runtime_status` schema 不变。
- [ ] 完整测试、baseline DSP 确定性字段、boundary/performance strict
  benchmark 通过；DSP 算法、默认 profile、事件/混音、蓝牙流、USB/IP、
  输出仲裁、UI 与已知问题范围无变化。

## 不做范围

- 实现 P0-01 全带宽触觉波形直通、统一波形样本格式/波形总线/Source 接口、
  48 kHz PCM 直达 USB 4 声道或蓝牙 `0x32/0x36`、素材播放引擎/素材库或
  P0-04 统一输出调度器/仲裁；上述内容仍按 ADR-0001/0002/0003/0005 另行
  决策。
- 修改 DSP 算法、默认 profile 数值、频段/载波集合、macro 钳制范围、
  `HapticMixer`、事件目录/合成、采样率 `RATE` 的实际值或 HOP/NFFT 结构。
- 新增 per-carrier 交叉淡化、频段重映射的额外平滑层、新锁或配置键；
  修改 USB/IP、UAC、VHCI、蓝牙流/降采样/音频路由、校准工作流、运行状态
  投影、CLI 或 UI 布局/文案。
- 修复已知问题 #11/#12/#13；修改 `docs/roadmap-issues.md` 或改写
  ADR-0001/0002/0003/0005 的既有结论。

## 迁移与回退

- 迁移顺序：`haptic_profiles` 增加 schema/快照/`RATE`/boost 钳制 →
  `HapticEngine` 构造校验与 `reconfigure`、状态保留与增益平滑 →
  `Engine` 同源快照与刷新/回退矩阵 → 补充测试、baseline 断言与文档。
- 兼容面保留：`resolve_profile`/`resolve_from_config`/
  `config_signature` 的输入钳制、默认回退与签名口径；`HapticEngine`
  默认输出与初始增益行为；`Engine` 配置键、状态 schema、锁与音频块时钟
  语义；无协议、配置或持久化数据格式迁移。
- 行为收紧：直接向 `HapticEngine` 传入非法 profile 或越界 `output_gain`
  现在抛 `ValueError`；正常配置路径经 `resolve_profile`/snapshot 始终产出
  合法 profile，用户配置界面不受影响；外部脚本若依赖旧静默回退需先修正
  profile。
- 回退：无持久化格式变化，可直接还原 `00472d8` 涉及的三个实现模块与测试，
  回到“配置变化时重建引擎、构造宽松”的旧行为；回退会丢失原地状态保留
  与严格校验，但不会破坏配置兼容性。ADR 状态保持 Proposed，等待评审。

## 风险与未验证项

- 严格构造校验会拒绝旧版可静默接受的非法 `output_gain`（非有限、负值、
  `>4`）及结构错误的直接 profile；依赖旧宽松行为的调用方需要修正输入。
- band 数不兼容的配置仍走整体重建，会丢失 STFT/底噪/包络/AutoGain/相位等
  分析状态并可能产生瞬时跳变；当前用户配置只调整宏参数（band 数固定为
  3），该路径主要面向直接调用/未来自定义 profile。
- 原地切换载波频率或频段边界时仅保证相位、包络与幅度 ramp 连续，不提供
  per-carrier 交叉淡化；频段边界变化后旧 `env` 按新索引/阈值继续解释，
  可能产生短暂包络/音色过渡，未做听感或实机音圈验证。
- 1-HOP（10 ms）输出增益 smoothstep 是固定时间窗，未针对全部素材/响度
  变化做主观音质评估；确定性测试只验证公式、端点、形状与 dtype。
- `reconfigure()` 无内部锁，公开调用方若不在 `process()` 同一串行化域内
  调用会产生竞态；`Engine` 已在 `_audio_process_lock` 内保证安全，直接
  使用 `HapticEngine` 的代码需自行约束。
- 配置快照不是跨四键的全局事务，并发写入仍可能让快照得到一次混合代际的
  配置并短暂应用；下一块会检测廉价签名变化并收敛，但极端高频并发写入下
  可能多一次重配置/刷新；未做多线程压力/实时调度抖动测量。
- 未做实机 USB/BT 触觉输出、听感爆音或 10 ms 实时线程预算衰减验证；
  结论来自确定性单测、HEAD golden、baseline DSP 字段与 strict benchmark。

## 参考

- `ds5/haptic_profiles.py`、`ds5/dsp.py`、`ds5/engine.py`、`ds5/config.py`
- `tests/test_dsp_reconfigure.py`、`tests/test_haptic_profiles.py`、
  `tests/test_engine_debug_studio.py`、`tests/test_baseline_measure.py`
- `tools/baseline_measure.py`（`--section dsp`）、
  `tools/ds5_benchmark.py`（`--mode boundary --strict`、
  `--mode performance --strict`）
- `docs/adr/0001-haptic-waveform-bus.md`、
  `docs/adr/0002-latency-and-clock-contract.md`、
  `docs/adr/0003-output-arbitration.md`、
  `docs/adr/0005-bt-stream-pipeline-boundary.md`
- `docs/roadmap-issues.md`（仅关联说明，未修改）、提交 `00472d8`
