# ADR-0009: USB/IP 设备后端端口显式化与 UAC 状态所有权

- 状态：Proposed
- 日期：2026-12-24
- 关联 ADR：ADR-0005 蓝牙音频/触觉流边界与所有权、ADR-0006 运行状态只读投影与观察
  接口、ADR-0007 默认输出所有权收敛与音频路由边界、ADR-0008 校准工作流所有权与基线
  边界；ADR-0003 输出调度与来源仲裁仅原则关联（不实现 P0-04）
- 关联路线图：无（与 ADR-0003/P0-04 仅原则关联，不实现输出仲裁；不修改
  `docs/roadmap-issues.md`）
- 决策者：待评审

## 背景与问题

`ds5/usbip/server.py` 的 `DeviceBackend` 此前只是服务端文件内的回调基类，而 UAC 控制
值在服务端与 `BridgeBackend` 之间各存一份，钩子调用依赖运行时按字符串 `getattr`：

- 服务端用 `_backend_call_result(name, *args)`/`_backend_call(name, *args)` 按名称
  查找 backend 方法，缺省返回 `(True, None)`，调用点无法从接口上看出对象需要提供
  哪些钩子；`on_alt_setting` 与 `fill_iso_in_packets` 甚至不在基类中，只靠鸭子类型
  存在。
- UAC 当前控制值在 `UsbipServer._audio_state`（配 `_audio_lock` 与
  `_get_cached_audio`/`_set_cached_audio`）与 `BridgeBackend.audio_values`（配
  `audio_lock` 与 `_audio_value`）各有一份；服务端处理请求时写自己的缓存，而
  `BridgeBackend` 的增益计算读自己的字段，同一概念有两个所有者。
- UAC 常量（`UAC_MUTE`/`UAC_VOLUME`/单元号/音量范围/采样率）与编解码/coerce 逻辑
  在服务端与桥接模块重复定义或复制，行为可能漂移。
- `BridgeBackend._speaker_gain()`/`_mic_gain()` 先用一次锁读 mute、再用一次锁读
  volume，两次读取之间若发生 SET_CUR 可能得到不一致的静音/音量组合（撕裂读）。
- 非 `DeviceBackend` 的鸭子类型对象（测试与既有调用方）需要继续工作，但动态解析、
  缺省方法与失败处理语义没有稳定契约。

本决策只显式化 USB/IP 设备后端的端口接口并统一 UAC 状态所有权，不改变 USB 协议、
描述符、VHCI、蓝牙流、引擎、音频路由、UI/CLI 或配置行为，也不实现 ADR-0003 的
输出调度/来源仲裁（P0-04）。它是所有权收敛系列（ADR-0005~0008）的延续：与
ADR-0006 的观察接口、ADR-0007 的默认输出路由、ADR-0008 的校准工作流无直接依赖或
行为变更，但采用相同的“单一所有者 + 显式接缝”原则；与 ADR-0005 有直接的交集
（见下）。

## 现状基线

- `ds5/usbip/server.py`（0.3.5）：`DeviceBackend` 定义 `on_hid_out`/`take_hid_in`/
  `on_iso_out`/`submit_iso_out`/`fill_iso_in`/`on_audio_control`/
  `get_audio_control`/`get_feature_report`/`set_feature_report` 9 个回调；
  `_backend_call_result`/`_backend_call` 负责 `getattr(self.backend, name, None)`、
  异常捕获与 `backend.<name> failed: {exc}` 记录；`on_alt_setting` 与
  `fill_iso_in_packets` 仅在调用点按名称探测。`UsbipServer` 拥有
  `_audio_state`/`_audio_lock` 及 `_decode_audio_value`/`_encode_audio_value`/
  `_coerce_audio_value`。
- `ds5/bridge.py`（0.3.5）：`BridgeBackend` 拥有 `audio_values`/`audio_lock`、
  `_audio_value()`、`on_audio_control()`/`get_audio_control()` 与
  `_speaker_gain()`/`_mic_gain()`；UAC 常量在 `bridge.py` 与 `server.py` 各自定义。
- ADR-0005 记录 `BridgeBackend` 保留 UAC 音频控制值与 `audio_lock`，并写明“是否改为
  单次原子读取另行决定”；当时状态保持优先级为
  `_mic_toggle_lock -> ioctl_lock -> backend.lock -> pipeline.lock`，`audio_lock`
  只做短快照。
- 现有测试覆盖服务端 UAC 请求、钩子失败日志/STALL 行为、`BridgeBackend` 增益计算
  与真实线程集成；无独立端口模块或 UAC 状态单元测试。

## 决策

采用纯 mixin 端口 + 显式方法调用 + backend 持有 `UacControlState` + 薄 duck adapter：

- `ds5/usbip/uac.py`（仅标准库）集中 UAC 常量、`decode_audio_value`/
  `encode_audio_value`/`coerce_audio_value`、`speaker_gain`/`mic_gain` 纯函数与
  `UacControlState`。
- `ds5/usbip/ports.py`（仅标准库）定义 `HidPort`/`UacPort`/`IsoPort` mixin、
  `DeviceBackend` 组合、`BackendHookError` 与 `_DuckBackendAdapter`；`UacPort` 提供
  `uac_set_cur`/`uac_get_cur` 编排与懒加载 `uac_state`。
- `UsbipServer` 删除字符串 `getattr` 调度与自己的音频缓存/锁，改为显式调用端口方法；
  `server.backend` 属性仍返回调用方传入的原始对象，内部经薄 adapter 调用。

### 端口 mixin 与 11 个显式钩子

- `DeviceBackend(HidPort, UacPort, IsoPort)` 保持原类名与导入路径（`ds5.usbip` 与
  `ds5.usbip.server` 继续 re-export），现有 `isinstance`/继承/覆写/实例 patch 用法
  不变；端口是 mixin 而非独立对象，也不缓存绑定方法。
- 11 个显式钩子及缺省语义：
  - `HidPort`：`on_hid_out`（no-op）、`take_hid_in`（`None`）、
    `get_feature_report`（`None` → stall）、`set_feature_report`（`False` → stall）；
  - `UacPort`：`on_alt_setting`（no-op）、`on_audio_control`（no-op 返回 `None`）、
    `get_audio_control`（返回 `None` → 使用已存值）；
  - `IsoPort`：`on_iso_out`（no-op）、`submit_iso_out`（默认内联调用
    `self.on_iso_out(frames)`）、`fill_iso_in`（`bytes(max(0, max_bytes))`）、
    `fill_iso_in_packets`（返回 `None` → 回退 `fill_iso_in`）。
- Base 钩子不触碰 UAC 状态、不互相调用；UAC 请求的读写只由 `uac_set_cur`/
  `uac_get_cur` 与 backend 覆写决定。

### UacControlState 单一所有权

- `UacControlState` 以 `(unit, selector, channel)` 为键保存当前值，初始为空，不做
  范围校验，仅提供状态读写与 `snapshot()` 副本；内部一把锁保护状态，无版本号、无
  监听器、无事件总线。
- 增益读取使用 `read_mute_volume(unit, channel=0)` 在单次锁内同时读取 mute 与
  volume，`speaker_gain()`/`mic_gain()` 再经纯函数换算，消除旧两次锁撕裂读。
- 常量与编解码逻辑从 `server.py`/`bridge.py` 原样迁入 `uac.py`：
  `uac_get_cur` 对 `coerce_audio_value` 抛出的 `TypeError`/`ValueError` 仍静默
  忽略，`OverflowError` 保持旧逃逸边界；`UAC_VOLUME_RANGES` 在
  `server.py`/`bridge.py` re-export 时为隔离副本。
- 状态由 backend 对象持有：`DeviceBackend.__init__()` 立即创建；
  未调用 `super().__init__()` 的子类通过懒加载（模块级初始化锁）仍获得恰好一个
  独立状态；同一 backend 被新 `UsbipServer` 复用时继承状态，连接断开不清理，
  替换 backend 后服务端读写新 backend 的状态，旧 backend 状态隔离。

### 显式钩子调用与失败边界

- `UsbipServer` 删除 `_backend_call_result`/`_backend_call`、`_audio_state`/
  `_audio_lock` 与缓存 helper；每个调用点直接传入当前 adapter 的端口方法：
  - `_call_backend_hook` 捕获普通异常与 `BackendHookError`，记录
    `backend.<name> failed: ...` 到 `last_error`，非 trace 用 `log.warning`、
    trace 用 `log.exception`；`BackendHookError` 携带内层钩子名与 cause。
  - `_call_uac_orchestrator` 只把 `BackendHookError` 视为钩子失败；解码/校验/
    coerce/编码错误（尤其 `coerce_audio_value` 的 `OverflowError`）保持历史逃逸
    边界，不记录为 `backend.* failed`。
  - 每个调用点的 STALL/OK/零填充/回退语义逐项保留；断线 `_reset_alternates` 的
    异常被捕获并记录，不逃逸且不掩盖导致断线的原始异常。
- `_handle_uac_ac` 走 `backend.uac_set_cur`/`backend.uac_get_cur`，保留：GET_CUR 先
  读状态、再走 `get_audio_control` 覆盖、再以解析值调用 `on_audio_control`；get
  覆盖不提交而 on 返回非 `None` 才提交；commit-before-encode；`limit=0`/
  `w_length=0`、GET_MIN/GET_MAX/GET_RES 与 AudioStreaming 采样率分支不变。

### Duck adapter 与 backend 生命周期

- `backend` 属性保持原对象（可设置、可读回）：`DeviceBackend` 实例直接使用，其他
  对象包装为 `_DuckBackendAdapter`（继承 `DeviceBackend`，每次调用动态解析目标属性）。
- 目标属性缺失或显式为 `None` 时回退 Base 缺省实现；非 `None` 非 callable 属性仍
  被调用并产生 `TypeError`，由服务端钩子边界捕获、记录并返回 STALL/回退。
  `uac_set_cur`/`uac_get_cur` 不转发给 duck 对象，adapter 继承编排并使用自己的
  `UacControlState`，仅转发 `on_audio_control`/`get_audio_control` 钩子。
- 请求入口捕获当前 adapter 一次并在整个请求（含控制请求传播）中使用，请求进行中
  替换 `server.backend` 下次请求生效；断线复位重新解析当前 adapter；同一 backend
  实例配新 server 继承状态。
- 行为收敛：仅实现 `on_iso_out` 的 duck 对象经默认 `submit_iso_out` 内联调用
  `on_iso_out`（旧路径按名称探测 `submit_iso_out` 缺失时会跳过，不会调用
  `on_iso_out`）；adapter 需转发 duck 的全部 11 个钩子，含 `fill_iso_in_packets`。

### BridgeBackend 迁移

- `BridgeBackend.__init__()` 调用 `super().__init__()`，删除 `audio_values`/
  `audio_lock`/`_audio_value`；`on_audio_control`/`get_audio_control` 改为读写同一
  `uac_state`（Base 钩子保持 no-op/`None` 语义）。
- `_speaker_gain`/`_mic_gain` 保留为私有主实现（供既有 patch 接缝），新增公开
  `speaker_gain`/`mic_gain`/`gain(unit=UAC_PLAYBACK_UNIT)` 反向委托；增益改为单锁
  读取。
- `UAC_MUTE`/`UAC_VOLUME`/`UAC_PLAYBACK_UNIT`/`UAC_MIC_UNIT`/`UAC_AUDIO_UNITS`/
  `UAC_VOLUME_RANGES`/`UAC_SAMPLING_FREQ` 从 `ds5.usbip.uac` re-export。
- 不引入跨模块 UAC 事件总线、版本/监听机制，也不把 UAC 状态接入 Engine、
  `BtStreamPipeline` 或 `AudioRouting`；它们仍按需读取 backend 的增益或状态快照。

## 实现状态与迁移结果（0.3.6）

- 已按本决策落地（`cc38550`）：新增 `ds5/usbip/uac.py`（192 行）与
  `ds5/usbip/ports.py`（256 行），`ds5/usbip/server.py` 改为显式端口调用与
  `UacControlState` 编排，`ds5/bridge.py` 删除重复 UAC 字段并补充 `super()`。
- 测试：新增 `tests/test_usbip_ports.py` 38 项（端口 MRO/默认值/失败矩阵、UAC
  状态/常量/编解码/编排/逃逸边界、日志形态、duck adapter 与生命周期）；完整测试
  1447 项通过，跳过项均为环境相关（4 项硬件/ALSA；无 PyGObject 环境另 8 项托盘
  测试）；baseline 确定性字段保持一致，`tools/ds5_benchmark.py --mode boundary
  --strict` 通过。
- 未改协议/描述符/vhci/btstream/engine/audio_routing/UI/CLI/config；已知问题
  #11/#12/#13 未修复；ADR 状态保持 Proposed，等待评审。

## 候选方案（未采用）

- 保留服务端字符串 `getattr` 调度，只把 UAC 状态/常量抽到模块：接口仍隐式，调用点
  无法静态看出对象契约，duck 缺省与非 callable 行为难以枚举，后续新增端口仍容易
  漂移。
- 把端口拆成独立可替换对象并缓存绑定方法：与 `server.backend` 动态替换、测试
  patch、继承 `DeviceBackend` 的现有 backend 及 `isinstance` 检查不兼容，迁移面
  扩大且无必要。
- 在 UAC 状态上增加版本号/监听器/事件总线，并把 Engine/BtStream/AudioRouting 接入
  变更通知：当前消费方只需按需读取增益或快照，不需要推送；引入监听器会扩大线程与
  生命周期契约，超出本次所有权收敛范围。
- 让 `UacControlState` 做范围校验/规范化：会改变旧缓存“原样存储、仅在编码/coerce
  边界报错”的行为，并可能与既有测试/调用方冲突；本次只迁移所有权与锁。

## 验收标准（可测量）

- [ ] `ds5/usbip/uac.py`/`ds5/usbip/ports.py` 仅导入标准库；测试用 AST 断言。
- [ ] `DeviceBackend` MRO 为 `HidPort -> UacPort -> IsoPort`，11 个钩子默认返回值
  符合上表；Base 音频钩子不读写状态、不互相调用；常量 re-export 且可变范围表隔离。
- [ ] `UacControlState` 初始为空、快照为副本、不做范围校验；懒加载并发只创建一个
  实例且不同 backend 状态隔离；speaker/mic gain 单次锁获取且只读取 channel 0；
  纯函数增益边界与原公式一致。
- [ ] UAC 编排顺序与提交语义（get 覆盖不提交、on 非 `None` 提交、commit-before-
  encode）；`uac_get_cur` 仅吞 `coerce` 的 `TypeError`/`ValueError`，
  `OverflowError` 逃逸且不记录钩子失败；服务端
  `limit=0`/`w_length=0`/GET_MIN/MAX/RES/AS 行为不变。
- [ ] 11 个钩子失败矩阵的 STALL/OK/回退、`last_error`、非 trace/trace 日志文本与
  异常信息符合旧语义；解码/校验错误不写日志/不记 `last_error`；断线复位异常被记录
  且不逃逸、不掩盖原始异常。
- [ ] duck adapter 动态解析、缺失/`None` 缺省、非 callable `TypeError`、不转发
  `uac_set_cur`/`uac_get_cur`、请求级捕获、断线重新解析、backend 替换/重连状态
  生命周期逐项有测试；仅 `on_iso_out` 的 duck 收敛有显式断言。
- [ ] 完整测试、`tools/baseline_measure.py` 确定性字段与
  `tools/ds5_benchmark.py --mode boundary --strict` 通过；协议/描述符/vhci/
  btstream/engine/audio_routing/UI/CLI/config 无行为变化。

## 不做范围

- 修改 USB/IP 协议、USB 描述符、VHCI 辅助、蓝牙流策略/编解码、引擎、音频路由、
  UI/CLI、配置项或持久化格式。
- 实现 ADR-0003/P0-04 输出调度或来源仲裁；跨模块 UAC 状态投影/事件总线/版本与
  监听机制；Engine/BtStream/AudioRouting 对 UAC 状态的订阅或集成。
- 改变 UAC 增益公式、音量范围、采样率、请求/编码顺序或既有错误边界；不做 UAC
  状态范围校验或持久化。
- 修复已知问题 #11/#12/#13；改写 ADR-0005 的历史结论（仅补充勘误）或 ADR-0006~
  0008 的既有决策。

## 迁移与回退

- 迁移顺序：新增 `uac.py` 常量/编解码/状态 → 新增 `ports.py` 端口 mixin 与
  `BackendHookError` → `server.py` 显式化 11 个钩子与 UAC 编排、删除字符串调度与
  私有缓存 → `bridge.py` 接入同一状态并保留兼容接缝 → 新增端口/UAC 验收测试并
  同步旧测试 → 文档与版本。
- 兼容面保留：`server.DeviceBackend`、`ds5.usbip.DeviceBackend` 与
  `server._decode_audio_value`/`_encode_audio_value`/`_coerce_audio_value` 兼容
  别名；`BridgeBackend` 的常量名与 `_speaker_gain`/`_mic_gain` 私有主实现；duck
  对象经 adapter 继续可用；未调用 `super().__init__()` 的 backend 懒加载状态。
- 无协议/数据/格式迁移，UAC 状态仅存在于内存。回退可直接恢复 `cc38550` 前的
  `server.py`/`bridge.py` 并删除新模块；旧实现会回到服务端与 `BridgeBackend`
  双份缓存及两次锁读取，但无外部持久化影响。

## 风险与未验证项

- `uac_set_cur`/`uac_get_cur` 的 get→on→commit 不是跨钩子事务：状态锁只保护单次
  读写与 gain 快照，并发 SET_CUR/GET_CUR 仍可能按旧语义交错；本次只保证单次读取
  原子与所有权单点，不提供跨钩子隔离。
- duck adapter 每次调用动态解析目标属性，目标对象在请求中途修改/删除属性时看到
  的是调用当时的实现；请求级捕获只固定 adapter，不冻结 duck 上的属性查找。
- backend 替换后新状态随新 backend；若调用方替换为同一个 duck 实例会得到新的
  adapter 状态（状态归 adapter/backend 而非 duck 自身），依赖旧实例状态的调用方
  需改为复用同一 backend 实例。
- 行为收敛（仅实现 `on_iso_out` 的 duck 现在会被默认 `submit_iso_out` 调用）可能
  影响依赖旧“静默跳过”行为的调用方；`UacControlState` 不做范围校验，非法值仍可能
  在后续编码/coerce 时才暴露。
- 未做实机 USB/IP 压力或真实内核 `snd-usb-audio` 长时间交互测试；由确定性测试、
  假 backend 与既有真实线程集成测试覆盖。真实硬件上的 UAC 控制并发时序未另行
  测量。

## 参考

- `ds5/usbip/uac.py`、`ds5/usbip/ports.py`、`ds5/usbip/server.py`、`ds5/bridge.py`
- `tests/test_usbip_ports.py`、`tests/test_usbip.py`、`tests/test_bridge.py`、
  `tests/test_performance_boundaries.py`、`tests/test_latency_scenarios.py`
- `docs/adr/0005-bt-stream-pipeline-boundary.md`（0.3.6 勘误）、
  `docs/adr/0003-output-arbitration.md`、`docs/adr/0006-runtime-status-projection.md`、
  `docs/adr/0007-audio-routing-ownership.md`、
  `docs/adr/0008-calibration-workflow-ownership.md`
- `docs/roadmap-issues.md`（仅关联说明，未修改）、提交 `cc38550`
