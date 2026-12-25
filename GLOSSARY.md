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

**架构主线（architecture mainline）**（规划中）：
从实时基础层、统一执行层到结构化意图层的单一演进主线，对应 ADR-0019、
v0.5+ PRD 与路线图；一层一阶段推进，阶段二/三设决策门，不等同于一次性
重写或三个独立项目。
_Avoid_：架构大重构、三方向路线、平台重写

**实时核心（RenderCore）**（规划中）：
阶段一规划的单设备样本域实时核心 seam，拥有 10 ms 块渲染、预分配/复用
缓冲、不可变**渲染计划**执行与输入/输出边界；旧默认路径作为 LegacyProgram
保留，不承诺 Python 硬实时。
_Avoid_：实时内核、音频线程、render worker、硬实时引擎

**不可变渲染计划（RenderPlan）**（规划中）：
提交给**实时核心**的不可变渲染计划，描述本块的活跃源/参数/时间/限幅与
provenance，由控制面或编译产物构建；热路径不读取配置、不重新推导规则。
_Avoid_：每块配置、渲染配置、plan 拷贝、动态渲染描述

**主时钟联合（ClockFederation）**（规划中）：
阶段一规划的统一媒体时钟模型/接口，将 host 48k、USB/UAC/PipeWire、
BT 45k/Opus/3k 与系统音频采集等时基换算到统一呈现时间，并标记
`measured`/`modeled`/`pending`；真机同步尚未验证。
_Avoid_：时钟同步器、主时钟模块、time sync、全局时钟服务

**呈现映射（PresentationMap）**（规划中）：
把事件、素材、cue 与控制发射的期限映射到具体链路呈现样本、提前量、
ring 深度与迟到/下溢策略的接口；未建立映射前不声称绝对呈现样本。
_Avoid_：延迟表、时间换算表、输出时间映射

**统一执行计划（Program IR）**（规划中，阶段二有条件）：
阶段二规划的类型化、不可变、带来源映射的执行计划，只把现有事件/素材/
补偿/限幅/延迟/cue/控制发射编译为固定执行图；不做 Score 创作 DSL/编辑器，
静态资源上界不等于墙钟证明。
_Avoid_：Score DSL、剧本语言、效果脚本、场景描述

**设备型号（DeviceModel）**（规划中）：
静态设备事实的版本化单源（型号/传输/链路/能力规则/固件解析/校准限制/
延迟模型）；与**设备身份**（加盐身份键）和**能力模型**（当前只读发布物）
区分，阶段一后作为行为权威。
_Avoid_：设备档案、设备配置表、设备描述符、设备特性表

**设备会话（DeviceSession）**（规划中）：
当前一次设备连接的会话状态（身份、协商能力、链路状态、所选 profile、
实测延迟、plan epoch）；不持久化，不等同于静态**设备型号**。
_Avoid_：设备实例、会话缓存、设备上下文

**意图入口（CueIngress）**（规划中，阶段三按具体目标触发）：
接收结构化游戏意图的入口边界，负责版本化会话/权限/限流/时钟同步/消息
边界并将不可信输入隔离在控制面；未确定具体游戏/引擎/模拟器目标与本地
接口策略前不实现、不新增 wire。
_Avoid_：游戏适配器、事件输入队列、cue 分发器、通用事件总线

**意图解析（CueResolver）**（规划中，阶段三）：
将结构化 cue（材质/动作/接触/状态/期限/优先级）以纯函数解析为触觉/
扬声器/扳机/灯效多模态计划的组件；复用 Program IR 与现有控制所有权，
未核实协议字节拒绝、不猜。
_Avoid_：事件翻译器、规则引擎、cue 调度器

**系统音频兜底（AudioFallback）**（规划中，阶段三）：
没有显式游戏 cue 时，以系统音频分析生成带 `provenance=inferred` 的触觉
兜底；不冒充游戏事实，与显式 cue 有明确优先级/混音/冲突规则。
_Avoid_：音频识别、AI 触觉、系统音频事实

**旧路径适配（LegacyProgram）**（规划中）：
冻结的旧默认 Python 路径/执行语义，用于兼容回归与回退；阶段二不承诺
原生 bit-exact，退役需用户兼容决策与退役条件满足。
_Avoid_：旧版引擎、兼容模式、legacy backend、旧代码备份

**证据等级（evidence level）**：
验证结论的分级：L0 离线确定性 → L1 仿真/模拟硬件 → L2 真机 USB/BT →
L3 人工听感/A-B；低等级证据不能替代高等级验收，模型值
`measured=False`/`pending_hardware` 不得宣称硬件达标。
_Avoid_：测试等级、置信度、性能承诺、benchmark 结论
