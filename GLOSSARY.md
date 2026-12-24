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
