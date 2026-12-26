# DS5Hub Linux

DualSense / DualSense Edge 在 Linux 下的桥接、触觉、音频与调试上下文。

## Language

**蓝牙桥接（Bluetooth bridge）**：
将蓝牙连接的手柄经 USB/IP 虚拟为 USB 复合设备，供内核驱动与音频子系统接管的工作方式。
_Avoid_：蓝牙转发、BT proxy

**蓝牙流（Bluetooth stream）**：
蓝牙连接下把手柄扬声器与握把触觉数据送往手柄的音频通路。
_Avoid_：蓝牙音频管线、BT audio pipeline

**仅触觉流（haptics-only）**：
没有扬声器输出时，只承载握把触觉数据的**蓝牙流**形态。
_Avoid_：0x32 流、省电音频

**流模式（stream mode）**：
**蓝牙流**的工作模式：**全量模式（FULL）**同时传输扬声器与触觉；**仅触觉模式（HAPTICS）**只传输触觉；**空闲模式（IDLE）**不发送流报文。
_Avoid_：stream state、功率模式

**静音门控（silence gate）**：
根据输入峰值与保持窗口判断是否仍有活动信号、是否需要发送**蓝牙流**的策略。
_Avoid_：音量阈值、mute detection

**音频序号（audio_seq）**：
**蓝牙流**中标识音频数据连续性的序号。
_Avoid_：音乐序号、opus 序号

**样本时钟（sample clock）**：
以宿主输出音频样本位置计数的单调时间基准，用于对齐宿主触觉调度；独立于**蓝牙流**的墙钟与 45 kHz 时基。
_Avoid_：采样时钟、sample timer

**时间线（timeline）**：
按**到点样本**组织待执行触觉命令、并在样本位置解析到期命令的调度序列；不读取墙钟。
_Avoid_：时间轴、调度队列

**到点样本（due_sample）**：
触觉命令在**样本时钟**上计划生效的绝对样本位置；未指定时保持“尽快播放”语义。
_Avoid_：到期样本、截止样本

**事件目录（haptic catalog）**：
对系统支持的触觉事件及其变体、默认强度与声像范围的统一登记，作为命令校验、
合成配方与界面展示的共同定义来源。
_Avoid_：事件注册表、haptic registry、事件白名单

**运行状态（runtime status）**：
引擎在运行时可被观察的当前事实（连接、音频、触觉、输入、校准等），由生产者更新，
消费方只读获取。
_Avoid_：系统状态、状态快照

**运行状态投影（runtime status projection）**：
把**运行状态**的原始来源整理成面向用途（总览、触觉、调试、实时、输入、校准）的
只读视图，不拥有状态、不触发副作用。
_Avoid_：状态拷贝、状态缓存、状态镜像

**默认输出（default sink）**：
系统当前把音频送往的输出设备；开启虚拟麦克风或接入 DualSense 时可能被改变，
需要恢复或由用户切换。
_Avoid_：主输出、系统声道

**输出路由 / 默认输出所有权（audio routing / default sink ownership）**：
对**默认输出**的发现、恢复、切换及相关状态与策略的单一归属；负责记住用户选择并
协调虚拟麦克风占用后的默认输出恢复。
_Avoid_：音频路由模块、sink 管理

**虚拟麦克风 claim（virtual mic claim）**：
虚拟麦克风启动到停止期间对**默认输出**占用与恢复状态的登记；记录占用前的输出，
停止或异常退出时释放并恢复。
_Avoid_：虚拟麦克风锁、mic 占用记录

**校准基线（calibration baseline）**：
永久保存生效的微调值基准，用于撤销临时校准与对比修改；由校准会话权威持有，并由
校准历史持久化。
_Avoid_：保存点、已保存缓存、当前值

**校准工作流（calibration workflow）**：
USB 有线手柄摇杆校准与微调的交互流程所有者，统一管理预检、引导校准、微调写入、
撤销/保存/历史与输入跟踪，独立于具体界面实现。
_Avoid_：校准窗口逻辑、界面校准状态机

**UAC 控制状态（UAC control state）**：
USB/IP 虚拟声卡当前生效的音量与静音控制值，由设备后端持有，供 UAC 请求与增益
换算共享读取。
_Avoid_：音频缓存、audio_values、共享音频表

**设备后端端口（device backend ports）**：
设备后端向 USB/IP 服务端暴露的显式回调集合（HID、UAC、等时音频），调用方直接
调用端口方法而不按名称动态查找。
_Avoid_：backend hook、回调字典、鸭子类型回调

**触觉 DSP 配置（haptic DSP profile）**：
描述音频转触觉 DSP 的频段分析、载波与输出增益的参数集合，支持 schema 校验与
原地热重配置。
_Avoid_：DSP 预设、haptic preset、触觉均衡器

**波形总线（haptic waveform bus）**：
位于 DSP/事件混音之后、输出阶段之前的触觉波形混合层；固定两层优先级
**波形源优先于 legacy mixed bed**，包含 240 帧交叉淡化、raw residual/单次
limiter/安全尾音与异常回退；默认关闭，无源时原样返回混音底床。
_Avoid_：第二混音器、waveform mixer、第三 Source

**混音底床（legacy mixed bed）**：
现有 DSP 与事件/层经 `HapticMixer` 合成出的触觉输出，作为**波形总线**的
下层输入；无活动波形源时逐样本透传，不作为独立混音器扩展。
_Avoid_：bed 缓存、旧混音器、底层音频

**扬声器 cue（speaker cue）**：
本应用在扬声器/耳机 ch0/1 加性混入的有界短音频片段，不替换系统音频；
受 cue/同步开关、单条 2 s、总容量、队列上限与淡入淡出约束。
_Avoid_：提示音队列、speaker clip、系统提示音

**延迟环（delay ring）**：
仅正向延迟、上限 200 ms 的环形缓冲，用于延迟触觉输出（`HapticDelayRing`）
或扬声器 cue 以对齐两侧时基；不可提前播放，超界钳制并计数。
_Avoid_：延迟缓冲、环形队列、delay buffer

**执行器响应校准（actuator response calibration）**：
对 DualSense/Edge 左右音圈频响、极性/相位、相对灵敏度与延迟建模并在
48 kHz 主机输出域补偿的机制；profile 为 opt-in，默认旁路。
_Avoid_：音圈均衡、actuator EQ、触觉均衡

**执行器校准 profile（actuator profile）**：
描述单设备/传输下执行器补偿参数（极性、增益、biquad/FIR、延迟等）与
provenance 的 schema 1 记录；按加盐设备身份/型号/传输/固件指纹匹配。
_Avoid_：校准预设、calibration preset、补偿预设

**校准来源（provenance）**：
执行器 profile 中必填的来源声明（`kind: synthetic|external_wav`、
`absolute_calibrated`、`research_pending`）；0.4.0 无外部证据时
`absolute_calibrated=true` 被 fail-closed 拒绝，不生成 hardware profile。
_Avoid_：数据来源标记、profile 元数据、外部证据

**设备身份（device identity）**：
由加盐 HMAC-SHA256 从原始 serial/uniq/MAC 派生的 32 hex `device_key` 及
不可变快照；原始标识不进入文件名、JSON、日志或 RuntimeStatus。
_Avoid_：设备 ID、序列号、机器码

**能力模型（device capabilities）**：
描述 DualSense/Edge 在 USB、BT 与虚拟 USB 链路下的能力表及降级语义的
只读模型，包含已采集元数据与缓存固件快照；默认关闭不发布。
_Avoid_：设备特性表、feature list、能力探测结果

**固件快照（firmware snapshot）**：
从 0x20 固件信息报告解析得到的只读快照，带 `source` 与
`usable_for_profile`；仅 live/本地 live 缓存来源可用于 profile 精确匹配，
静态缓存与合成数据不可用。
_Avoid_：固件指纹缓存、firmware info、固件版本缓存

**输出所有权（output ownership）**：
对触觉、扬声器、扳机、灯效、麦克风等控制字段明确默认 owner 与本应用
claim/释放规则的机制；默认不抢写内核/游戏字段，释放只针对本应用 claim。
_Avoid_：输出锁、控制权、字段锁

**控制接收端（ControlSink）**：
统一写出已 claim 字段的抽象（BT 桥接/内存/USB hidraw advisory），只接受
claim 字段子集与自动推导 valid flags；配套 `ControlCoordinator` 管理
claim/冲突快照/有界释放。
_Avoid_：控制驱动、control backend、sink 适配器

**控制任务调度器（ControlTaskScheduler）**：
在 `control_arbiter_mode='enforce'` 下由 Engine 约 20 ms host tick 驱动的
任务/过渡调度器；只经**控制接收端**写、只释放自有 claim，明确为 host
控制粒度而非样本级。
_Avoid_：控制线程、任务队列、效果时间轴

**采集策略（audio capture policy）**：
`audio_capture_backend` 的 `legacy|auto|pulse|pipewire` 取值及其目标解析、
回退与 MicBridge 采集规则；只控制采集/监听，不改变输出 backend 选择，
默认 `legacy`。
_Avoid_：录音后端、capture backend、采集后端选择

**纯 PipeWire 监听（pure PipeWire monitor）**：
不追加 `.monitor` 后缀、直接以 PipeWire 节点名为 target 并使用
`-P stream.capture.sink=true` 的 opt-in 监听路径；旧 Pulse/pwcat 路径与
默认 argv 逐字不变。
_Avoid_：原生监听、pw-cat 监听、PipeWire 录音

**延迟遥测（latency telemetry）**：
独立的 host 侧延迟采样（固定 ring、`TELEMETRY_SCHEMA_VERSION=1`），记录
块处理/写入/queue age/due 迟到等指标；默认关闭零开销，不扩旧 17/9/六视图
schema。
_Avoid_：性能日志、延迟统计器、telemetry 字段

**静态延迟预算（static latency budget）**：
列出 host/USB/BT 各组件延迟假设的静态模型；组件标记 `measured=False`/
`pending_hardware`，只用于规划，不代表真机达标或 p50/p95 目标断言。
_Avoid_：延迟目标值、延迟保证、实测预算

**渲染会话（RenderSession）**：
每代音频 generation 的唯一所有者：单调整数 generation token 与
`GenerationSnapshot`、输出句柄、块渲染/写入（`process_block`/`write_audio`）、
暂停输出阶段淡出（`pause_modes`/`advance_pause`）以及统一延迟清理 ledger
（retired generation、waveform 资源、旧 mixer；仅在持有 process lock 时排空，
当前 generation 与共享 mixer 永不被延迟路径清理）；Engine 只做薄委托，外部依赖
经显式 provider port 注入。
_Avoid_：渲染线程、render manager、音频会话

**时基权威（TimebaseAuthority）**：
扬声器时基与同步计划的单源权威：提供 48 kHz host / 45 kHz BT reservoir /
480 帧 Opus / 200 ms 延迟上限等常量（仅标准库导入），执行冻结的同步计划真值表
与 9600 帧延迟钳制；lookahead 通过 provider 或显式参数注入，未注入时按 modeled
pending（0.0 ms、libopus 不可用）报告，产出不可变**时基快照**。
_Avoid_：时钟管理器、time sync service、时基缓存

**时基快照（TimebaseSnapshot）**：
不可变只读的时基/同步计划快照（schema 1），包含离线时基模型、`SyncPlan`、
provenance（transport/downsampler、lookahead 来源与错误、plan fallback 及
resolver/timebase 错误）、去重 warnings 与 12 字段 `speaker_cue_status`；
始终标记 `measured=False`、`pending_hardware=True`，不宣称真机测量。
_Avoid_：同步快照、timebase report、时基状态缓存

**扬声器流协调（SpeakerStreamCoordinator）**：
扬声器流模式视图与转换（`StreamModeView`/`StreamModeTransition`）、按 generation
绑定 cue lane/wake/plan、块首模式快照与 cue 授权（FULL 或 BT wake 才可播放）、
cue 调度/取消/清理、lane 暂停淡出及固定 12 字段 `speaker_cue_status` 的唯一
所有者；`BtStreamPipeline` 仅暴露只读 `mode_snapshot` seam，不改变其流策略。
_Avoid_：stream 控制器、speaker 管理器、cue 调度器

**流模式源（StreamModeSource）**：
只读流模式观测端口，返回规范化的 `FULL`/`HAPTICS`/`IDLE` 或 `None`，并附带
`observed`、`uses_bt_bridge` 与 `bridge_present`；生产适配器
`BridgeStreamModeSource` 经**桥接生命周期**只读观察读取，测试使用
`StaticStreamModeSource`/`CallableStreamModeSource` 注入。
_Avoid_：模式 provider、stream mode getter、蓝牙模式读取器

**监听会话（MonitorSession）**：
纯 PipeWire/legacy/pulse 系统音频监听捕获状态的唯一所有者：实际捕获模式、
解析目标、声道数、legacy 捕获的默认输出、tap 实例、重试节流（能力失败 5 s、
打开失败 3 s）、错误状态与失效 tap 清理；目标与声道策略仍由**采集策略**
（`ds5.audio_capture`）解析，外部依赖经 provider port 注入。
_Avoid_：tap 管理器、monitor 状态机、采集会话

**桥接生命周期（BridgeLifecycle）**：
蓝牙桥接发现/构造、单一 busy lease、启动失败重试（默认 5 s）与延迟清理重试
退避（5 s 起倍增、上限 60 s）、错误合并/诊断捕获、当前 bridge 与只读观察结果
的唯一所有者；Engine 保留 bridge 线程、设备选择与非桥接状态发布，其余协作经
provider 回调注入。
_Avoid_：bridge 管理器、桥接状态机、BT bridge lifecycle

**桥接观察端口（BridgeObservationPort）**：
桥接只读观察端口，输出固定 9 键结果（`running`、`backend_present`、
`mic_status_available`、`error`、`driver_state`、`driver_error`、
`cleanup_errors`、`metrics`、`mic`）；生产适配器只调用 `Bridge.observe()` /
`mic_status()` 而不触达有副作用的 `Bridge.running`，legacy/fake 测试替身由独立
兼容适配器处理，观察永不持有状态锁运行。
_Avoid_：bridge 状态读取器、observation adapter、bridge 反射接口

**波形运行时（WaveformRuntime）**：
每代音频 generation 的波形资源所有者：可选 `HapticBus`、挂载的
`WaveformPlayer`、懒建 `HapticAssetLibrary` 及其错误/key 状态、player↔bus 挂载
不变量、配置对账（启用/禁用/重建/移除）、暂停/恢复（冻结/恢复 source 游标）与
`render(render_waveform=...)`、播放控制 API 与固定状态 schema；默认
`waveform_bus_enabled=False` 时不构造资源也不导入波形适配器。
_Avoid_：波形管理器、waveform session、素材运行时

**合成准备（SynthPreparation / PreparedSynth）**：
确定性事件合成的控制线程准备阶段：加载 SciPy `signal`、快照当前
transient/layer recipe 表、预构建全部 SOS 滤波与 seed 无关的 transient
modal/window 表，产出不可变可复用的 `PreparedSynth`；热路径的 `HapticSynth`
只查表与调用 `sosfilt`，不导入 SciPy 或构建表；准备失败默认返回 `None` 且不
修改全局状态（`strict=True` 时重抛）。
_Avoid_：synth 预加载、事件合成缓存、SciPy 初始化器

**补偿控制器（CompensationController）**：
执行器补偿生命周期控制器（ADR-0018）：解析/钳制 `haptic_compensation_*` 配置、
解析并加载 profile store、调用 `select_profile`、构造补偿器并经
`StageMountPort` 安装/替换/卸载到当前 generation 输出阶段（不触碰 delay
ring）、合并 provenance（`research_pending`/加载错误）与固定 8 字段
`actuator_compensation_status`；仅标准库导入，NumPy 由补偿器构造时按需导入。
_Avoid_：执行器校准管理器、compensation manager、补偿服务

**执行器 limits 单源（actuator limits）**：
`actuator_profiles` 与 `actuator_compensation` 共享的标准库数值边界单源
（`ds5/actuator_limits.py`）：采样率 48 kHz、biquad/FIR/delay/增益上下限、
pole limit 与 boost/headroom 配置范围及默认值；离线工具与只读状态路径不因此
导入 NumPy 或音频依赖。
_Avoid_：limits 常量副本、补偿上限表、硬编码阈值

**控制会话（ControlSession）**：
Engine 侧输出所有权控制会话（ADR-0013）：协调器选择与切换（USB hidraw 或经
Bridge 适配器的桥接协调器）、单一扬声器 claim 槽位与跨协调器迁移/释放、
observe 模式应用意图记录、`ControlTaskScheduler` 懒绑定/对账/关闭、固定 5 键
控制快照与任务状态 schema，以及关闭释放顺序（先 scheduler、再 USB 协调器、
最后不同的 Bridge 协调器，有界重试 2 次/5 ms）。
_Avoid_：控制管理器、claim 管理器、control runtime

**控制协调器端口（ControlCoordinatorPort）**：
与 `ControlCoordinator` 对齐的结构化协议端口（`claim`/`write`/`release`/
`release_all`/`release_pending`/`snapshot`/`claim_active` 及外部写入冲突记录）；
真实协调器直接满足，测试可注入仅覆盖所用子集的确定性 fake；配套
`BridgeControlPort`/`BridgeControlAdapter` 隔离 Bridge 属性探测。
_Avoid_：coordinator 包装接口、duck-typed coordinator、控制代理
