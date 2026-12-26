# ADR-0006: 运行状态只读投影与观察接口

- 状态：Proposed
- 日期：2026-12-24
- 关联 ADR：ADR-0002 延迟预算与样本时钟契约、ADR-0003 输出调度与来源仲裁、
  ADR-0005 蓝牙音频/触觉流边界与所有权
- 决策者：待评审

## 背景与问题

运行状态此前由 `Engine.status` 字典、各模块的 status/snapshot 方法与
`BridgeBackend` 字段直接拼装：总览页、触觉页、调试页、校准窗口与 `ds5ctl status`
各自读取引擎内部字段、私有 `_bridge`、`bridge.backend`，或调用重量级
`debug_snapshot()`。这带来几类问题：

- 读取路径与内部结构耦合，UI 需要知道桥接、麦克风与诊断字段的存放位置；
- 50 ms 实时刷新与校准 tick 会连带读取/拷贝无关的输出与遥测字段；
- `Engine._bridge_cond` 与 `Bridge.lock` 若在持锁时交叉调用，存在阻塞/死锁风险；
- legacy 方法既是外部兼容接口又被内部读取路径调用，存在递归与两套默认值的风险；
- 桥接状态、警告与健康度分散在 `Engine.status` 与 Bridge 观察值之间，来源权威
  不明确。

本次决策采用候选 3：引入语言/依赖无关的只读投影与公开只读观察接口，先统一读取
边界，不动写侧状态所有权。

## 现状基线

- `Engine.status` 是 126 处写入的共享字典，字段供 UI、CLI 与诊断包读取；`Engine`
  另有 `haptic_status()`/`debug_snapshot()`/`debug_input()`/
  `calibration_availability()` 四个 legacy 方法。
- `BridgeBackend.debug_metrics()` 返回 17 个固定键；`Bridge.debug_metrics()` 只包装
  backend 指标，没有公开只读观察接口；`Bridge.running` 在 backend 已停止且带错误
  时会把 backend 错误写入 `_error`。
- `DebugState.snapshot()` 返回含输出、计数、速率、采集与时刻的完整快照；
  `DebugState.input_snapshot()` 仅返回输入。
- `Engine._sync_virtual_mic()`、`_sync_mic()` 与 `_bridge_step_owned()` 曾在
  `_bridge_cond` 内访问 `bridge.backend` 或调用 Bridge 属性。

## 决策

采用候选 3：以 `ds5/runtime_status.py` 提供只读视图投影，以 `Bridge.observe()`
提供公开只读观察接口；真实 Engine 只向投影注入叶子 provider，legacy 方法改为薄
委托，`Engine.status` 与现有写入路径保持兼容。

### 只读投影与六个视图

- `ds5/runtime_status.py` 仅使用标准库，不导入 GTK、numpy/scipy、engine、bridge、
  audio、mic 或 calibration；导出 `RuntimeStatus`、`RuntimeSources` 与
  `SCHEMA_VERSION = 1`。
- 六个视图各有单一用途：`overview()` 总览（设备/健康度/音频/麦克风/默认输出/桥接
  警告/事件端口）、`haptics()` 触觉（启用、连接、链路形态、运行状态与事件/时间线
  组件）、`debug()` 调试遥测（完整设备/桥接指标/音频/事件/触觉/校准）、`live()`
  轻量实时（输入、计数、速率、采集、时刻、连接与电量，不含输出）、`input()` 仅
  输入快照、`calibration()` 校准可用性（可用性、原因、中文提示、会话状态）。
- 每次调用生成新的 best-effort 快照：不做缓存、不持锁、跨 provider 非原子；provider
  异常收敛为文档化默认值。返回容器均为普通 Python 容器的深拷贝，保持 tuple/bytes
  等 legacy 类型，调用方修改不会影响生产者。单次视图内每个 provider 至多读取一次。
- `Engine.runtime_status()` 每次返回动态绑定的轻量对象，通过闭包读取当前
  `status`/`link`/`device`/`config`/clock 等叶子值；Engine 不持有投影对象，避免循环
  引用，旧投影也能看到后续 `status` 变化与时钟替换。

### 叶子 provider 与防递归规则

- `RuntimeSources` 是叶子 provider 接缝，提供 status/link/device/config/profile、
  clock、Bridge 观察与麦克风状态、事件服务与混合器状态、DebugState 三种快照、
  sample_pos/stale_blocks、校准会话等原始读取；所有字段可选，每个都是动态读取当前
  值的可调用对象。
- 真实 `Engine` 的 source 只使用原始叶子与公开观察方法，故意不注入 legacy 方法；
  `haptic_status()`/`debug_snapshot()`/`debug_input()`/`calibration_availability()`
  改为投影的薄委托。防递归规则：legacy 方法不得成为真实 Engine 的投影来源，测试
  断言六视图不会调用它们。
- `RuntimeStatus.from_engine_like()` 仅用于 UI fake/外部 engine-like 对象的兼容回退，
  只读公开属性/方法，不触碰私有 `_bridge`；真实 Engine 必须使用
  `Engine.runtime_status()` 绑定，UI/CLI 仅在缺少该绑定时回退。

### 来源权威、兼容与 mic 归属

- `Engine.status` 继续是桥接状态、警告与健康度的权威来源，UI 文案与警告优先级
  （`driver` > `cleanup` > `error`）保持不变；`Bridge.observe()` 只补充 mic 摘要、
  桥接运行/错误观察与指标，不改写 `Engine.status`，也不改变健康度推导。
- 投影不做二次 mic 清零：桥接/引擎等生产者负责在生命周期变化时更新或清理 mic
  字段，投影按原始值呈现；`overview()` 保留已有 mic 电平/错误值。
- legacy 输出保持键、类型、默认值与中文提示：`haptic_status()` 从 `haptics()` 取
  legacy 六键，`debug_snapshot()` 等价 `debug()`，`debug_input()` 等价 `input()`，
  `calibration_availability()` 等价 `calibration()`；`debug()` 保留 tuple 等 Python
  类型与深拷贝语义，`json.dumps(debug())` 可序列化，诊断包使用的字段形状不变。

### Bridge 公开只读观察接口

- `BridgeBackend.mic_summary()` 返回轻量标量摘要（不取锁、不调用 `mic_status()`）；
  `Bridge.mic_summary()` 返回摘要副本或 `None`，异常/非 dict 收敛为 `None`；
  `Bridge.mic_status()` 为 pass-through，保留异常、非 dict 与缺键分支，调用方通过
  `observe()` 的 `backend_present`/`mic_status_available` 区分“无 backend”与
  “backend 返回 None”。
- `Bridge.observe(include_metrics=True)` 为纯只读观察：不获取 `Bridge.lock`，不调用
  带副作用的 `Bridge.running`，不启动线程、不做 ioctl、不写流状态或惰性错误字段；
  逐字段容错，metric 与 mic 读取隔离，某字段失败不影响其余字段；跨字段读取不加锁，
  属于非原子 best-effort 观察。`include_metrics=False` 时不调用 `debug_metrics()`，
  `metrics` 为空 dict。
- `debug_metrics()` 的 17 个键保持不变；Engine 的 `_sync_virtual_mic()`、
  `_sync_mic()` 与 `_bridge_step_owned()` 改为通过公开观察/`mic_status()` 读取，
  真实 Bridge 路径不再直接穿透 `bridge.backend`（仅 legacy 测试替身保留公开属性
  回退）。Engine 在 `_bridge_cond` 内只复制 Bridge 引用，不在持锁状态调用 Bridge。

### 轻量路径与 UI/CLI 迁移

- `DebugState.live_snapshot()` 新增不含输出的轻量视图；`debug_input()` 保持 input-only
  轻量语义，校准 tick 与自动外圈只读取该轻量输入，不再调用 `debug_snapshot()`。
- 调试页 50 ms tick 只调用 `live()`，0.5 s 遥测节拍才调用 `debug()`；总览页使用
  `overview()`（不再访问 `_bridge`、backend 或裸 status/link），触觉页使用
  `haptics()`；`ds5ctl status` 改读 `overview()` 且输出文本逐字不变；`ui/tray.py`
  未改。

## 实现状态与迁移结果（0.3.3）

- 已按本决策落地（`07d477c`、`e39b6c3`）：新增 `ds5/runtime_status.py`，Bridge 增加
  `mic_summary()`/`mic_status()`/`observe()`，Engine legacy 方法改为薄委托，UI/CLI/
  校准窗口迁移到投影视图。
- 验证：新增 `tests/test_runtime_status.py`，并补充 Bridge 观察接口、Engine 动态绑定
  与防递归、DebugState 轻量视图、mic 桥接以及 UI/CLI 迁移测试（`tests/test_bridge.py`、
  `tests/test_engine.py`、`tests/test_engine_debug_studio.py`、
  `tests/test_debug_state.py`、`tests/test_mic_bridge.py`、`tests/test_ui_logic.py`）；
  完整测试 1262 项通过、4 项跳过；基线确定性字段一致；
  `tools/ds5_benchmark.py --mode boundary --strict` 通过。
- 偏差与未做项：投影为非原子 best-effort，不含缓存/写接口；`Engine.status` 的 126
  处写入未重构；P0-03 延迟预算与 P0-04 输出仲裁不在本决策范围；已知问题 #11/#12/#13
  未在本版修复。

## 验收标准（可测量）

- [ ] 真实 Engine 的六个视图只调用叶子 provider/公开观察接口，不调用四个 legacy
  方法；防递归测试覆盖。
- [ ] legacy 方法的键、类型（含 tuple/bytes）、默认值与中文提示保持不变，诊断包
  格式不变，`debug()` 可 `json.dumps` 序列化。
- [ ] `Bridge.observe()` 在 `Bridge.lock` 被持有时不阻塞、不调用 `Bridge.running`、
  `include_metrics=False` 不调用 `debug_metrics()`；metric/mic/错误字段隔离；
  `debug_metrics()` 17 键不变。
- [ ] 调试页 50 ms tick 与校准 tick/自动外圈只走 `live()`/`input()`；CLI `status`
  输出逐字一致且输出文本测试通过。
- [ ] 完整测试、基线确定性字段与 `tools/ds5_benchmark.py --mode boundary --strict`
  通过。

## 不做范围

- P0-03 低延迟与缓冲工程、P0-04 统一输出调度器（含延迟预算、输出仲裁与跨时基映射）。
- 重构 `Engine.status` 的 126 处写入或做写侧事件化收敛（后续另开 Issue）。
- 添加缓存、锁、原子快照或任何写接口；修改 Bridge 流行为、UI 文案/优先级、托盘与
  诊断包格式。
- 修复已知问题 #11/#12/#13。

## 候选方案（未采用）

- 继续由调用方直接读取 `Engine.status`、私有 `_bridge`/`bridge.backend` 或 legacy
  方法：改动最小，但耦合、递归、锁顺序与 50 ms 路径开销均未解决。
- 引入带缓存/加锁的统一状态对象：需要生命周期与失效策略，且先要收敛 126 处写侧，
  范围过大；投影先保持无状态只读。
- 让投影直接在 `Bridge.lock` 内读取 backend：与 `Engine._bridge_cond` 存在锁顺序
  风险，且会暴露私有实现。

## 风险与未验证项

- 非原子 best-effort 视图在并发状态变化时可能跨区段观察到不同时刻的状态，不应用于
  控制决策；需要一致性的写侧/仲裁场景需另行设计。
- `from_engine_like()` 的 legacy 回退只保证 UI fake 兼容，新增字段可能缺失；真实
  Engine 必须走 `runtime_status()` 绑定。
- `Engine.status` 写入侧尚未收敛，后续若迁移来源权威，需同步评估投影视图与诊断包。
- 本决策未改变硬件/协议路径；真实 GTK 交互与硬件的长跑表现未单独测量，由离线单测
  与边界基准代表。

## 参考

- `ds5/runtime_status.py`、`ds5/engine.py`、`ds5/bridge.py`、`ds5/debug.py`
- `ui/app.py`、`ui/haptic_page.py`、`ui/debug_page.py`、`ui/calibration_window.py`、
  `ds5/cli.py`
- `tests/test_runtime_status.py`、`tests/test_bridge.py`、`tests/test_engine.py`、
  `tests/test_engine_debug_studio.py`、`tests/test_ui_logic.py`
- `docs/adr/0002-latency-and-clock-contract.md`、
  `docs/adr/0003-output-arbitration.md`、
  `docs/adr/0005-bt-stream-pipeline-boundary.md`

## 勘误/更新（0.3.9，见 ADR-0015、ADR-0013）

- **旧接口不扩**：0.4.0 不扩 `debug_metrics()` 17 键、`Bridge.observe()` 9 键、
  RuntimeStatus 六视图与 `SCHEMA_VERSION = 1`；新增遥测通过独立
  `LatencyTelemetry` + `RuntimeStatus.telemetry()` +
  `TELEMETRY_SCHEMA_VERSION = 1` 提供，默认关闭零记录/零分配/无新线程，
  `RuntimeSources` 增加可选 telemetry provider（详见
  [ADR-0015](0015-quality-bt-downsampler-latency-telemetry-config.md)）。
- **queue meta**：`iso_out_queue` 保持 `deque[bytes]` 形状；并行 `_iso_out_meta`
  存 `enqueued_monotonic`/`byte_len`，与 data 同锁同增删；外部直接 append/pop
  导致长度不一致时快照返回 `age_available=False`，不抛异常。
- **control snapshot**：输出所有权观察通过 `ControlCoordinator.snapshot()`
  同一固定 schema（`mode/claims/foreign_write_conflicts/pending_unreleased/
  release_failures` 等）经 `RuntimeStatus.telemetry()['control']` 与
  `Engine.control_status()` 暴露；`error_message` 截断/脱敏、不含原始身份；
  不改变六视图/17 键/9 键（详见
  [ADR-0013](0013-output-ownership-control-sink-p2-09.md)）。
- `RuntimeSources.capabilities` 为 ADR-0012 的可选只读 provider
  （`device_capabilities_enabled=False` 时不新增 key）；本 ADR 其余历史结论
  与防递归/只读约束保持不变。

## 勘误（v0.5.0）

- 摇杆校准功能已于 v0.5.0 移除：`RuntimeStatus.calibration()`、校准相关
  `RuntimeSources` 字段（`calibration_session` / `legacy_calibration_availability`）
  与 `debug()` 快照中的 `calibration` 键均已删除；调试页与其余视图保持不变。
