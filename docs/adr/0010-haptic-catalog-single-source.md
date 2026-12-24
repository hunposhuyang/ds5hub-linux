# ADR-0010: 触觉事件目录单源化与命令构建边界

- 状态：Proposed
- 日期：2026-12-24
- 关联 ADR：ADR-0001 触觉波形总线与素材播放、ADR-0002 延迟预算与样本时钟契约、
  ADR-0005 蓝牙音频/触觉流边界与所有权、ADR-0006 运行状态只读投影与观察接口
- 关联路线图：P1-05 触觉素材播放引擎、P0-04 统一输出调度器（本决策不实现二者，
  仅在命令构建层预留后续扩展点；不修改 `docs/roadmap-issues.md`）
- 决策者：待评审

## 背景与问题

触觉事件的目录定义、命令构建与展示元数据此前分散在多个模块，容易随改动漂移：

- `ds5/event_proto.py` 直接维护 `TRANSIENT_VARIANTS`/`LAYER_VARIANTS`、`Event`/
  `Layer` 值对象与 wire 校验逻辑；目录顺序、默认强度/声像与范围只存在于解析函数
  和常量中。
- `ds5/engine.py` 的 `studio_event`/`studio_layer` 为本地试听另写一套 `str()`/
  `float()` 强转、夹取、层 id 清洗与默认值，与 wire 协议的拒绝/错误语义不同。
- `ds5/event_synth.py` 从 `event_proto` 的变体表派生配方表，缺 base 配方时静默
  跳过，未知变体回退到 `default` 或首个变体，缺配方时回退 `_GENERIC_RECIPE`；
  目录声明与配方覆盖之间没有显式不变量。
- `ui/haptic_page.py` 持有事件/层中文标签与演示序列，目录新增或改名后缺少完整性
  校验，标签缺失只能静默回退原始事件名。

这些重复定义使“目录有哪些事件/变体、默认值与范围是什么、非法命令如何报错”没有
单一答案，也无法在新增事件时保证配方与界面元数据同步。

本决策只收敛**事件目录与命令构建**的所有权及配方/元数据覆盖边界，不改变 wire
协议字段、合成算法、引擎/混合器/蓝牙流行为，也不实现路线图 P1-05 素材播放或
P0-04 统一输出调度。

## 现状基线

- `ds5/event_proto.py`（0.3.6）：`TRANSIENT_VARIANTS` 为 11 个瞬态事件/46 个
  变体，`LAYER_VARIANTS` 为 2 个持续层事件/5 个变体；`Event`/`Layer` 为冻结
  dataclass；`_parse_event`/`_parse_layer` 定义 wire 错误码、文案与校验顺序；
  `_LAYER_ID_RE` 限制 ASCII `[A-Za-z0-9._-]{1,32}`，`_MAX_SEQ = 2**53 - 1`。
- `ds5/event_synth.py`（0.3.6）：`_TRANSIENT_BASE`/`_LAYER_BASE` 与 override 表
  生成 `_TRANSIENT_RECIPES`/`_LAYER_RECIPES`；存在 `_GENERIC_RECIPE`，缺 base
  的层事件被 `continue` 跳过，解析时未知变体依次回退 `default`、首个变体或通用
  配方。
- `ds5/engine.py`（0.3.6）：`studio_event`/`studio_layer` 在无 inbox 时返回
  `False`，否则本地构造命令并放入 session 0；非法输入捕获 `TypeError`/
  `ValueError` 返回 `False`，但 `10**400` 等整数转换 `OverflowError` 逃逸；
  `on=False` 的 studio 层忽略其余字段。
- `ui/haptic_page.py`（0.3.6）：内联 `EVENT_LABELS`、`LAYER_LABELS` 与
  `DEMO_SEQUENCES`，按 `TRANSIENT_VARIANTS`/`LAYER_VARIANTS` 构建试听控件。
- 现有测试覆盖 wire 解析、studio 试听、配方渲染与 UI 逻辑，但没有目录单源、
  配方覆盖或 UI 元数据完整性测试。

## 决策

引入仅标准库的 `ds5/haptic_catalog.py` 作为事件目录与命令构建的单一来源；
`event_proto`/`event_synth` 成为协议/合成适配层；UI 展示元数据独立为 GTK-free
模块。wire 与 studio 两个 profile 保留各自历史语义，不合并为同一套强转规则。

### 事件目录与值对象所有权

- `ds5/haptic_catalog.py` 是依赖叶子，不导入其他 `ds5` 模块、NumPy/SciPy、GI/
  GTK 或 UI；导出 `MISSING` 哨兵（区分省略参数与显式 `None`）、不可变
  `EventSpec`/`HapticCatalog`/`DEFAULT_CATALOG`、`CatalogError` 异常层次、常量与
  四个命令 builder。
- `DEFAULT_CATALOG` 原样保存 11 个瞬态事件/46 个变体与 2 个持续层事件/5 个
  变体，声明顺序、变体顺序、默认变体 `'default'`、默认强度（瞬态 0.6、层 0.4）、
  默认声像 0.0、强度范围 `(0.0, 1.0)` 与声像范围 `(-1.0, 1.0)` 与旧表一致。
- `EventSpec` 为冻结 dataclass，构造时校验 kind、非空唯一变体名、必须包含
  `'default'`、`default_variant == 'default'`、范围/默认值有限且落在范围内；
  `HapticCatalog` 不可变、保持声明顺序，拒绝重复事件名，提供按 kind 查询
  `events()`/`spec()`/`variants()`/`default_variant()`、`has()`/
  `require_variant()` 与 `all_specs()`/迭代/长度；未知事件/变体抛
  `UnknownEvent`/`UnknownVariant`（`code='unsupported_name'`）。
- `CatalogError(ValueError)` 携带 `code`/`message`/`field`/`kind`，子类
  `UnknownEvent`/`UnknownVariant`/`InvalidArgument` 供 wire 适配层精确映射。
- `Event`/`Layer` 冻结 dataclass 定义迁入目录模块，字段、默认值、不可变/哈希/
  相等语义不变；`event_proto` 与 `event_synth` 重导出同一类对象（identity 相
  同）。三模块任意导入顺序均无循环依赖。
- 层 id 规则固定为 ASCII `[A-Za-z0-9._-]{1,32}`（`validate_layer_id` 严格校验，
  `sanitize_layer_id` 保留旧 studio 过滤/截断行为）；`MAX_SEQ=2**53-1`、
  `MAX_LAYER_ID_LEN=32`、`LAYER_ID_PATTERN`/`LAYER_ID_RE` 及强度/声像常量唯一
  定义并可重导出。
- `TRANSIENT_VARIANTS`/`LAYER_VARIANTS` 由目录生成，仍为普通可变 `dict` 且值为
  `tuple`，保持旧键/变体顺序与公开映射用法；`event_proto` 保留 `_LAYER_ID_RE`/
  `_MAX_SEQ` 兼容别名。

### 命令构建的 wire / studio 双 profile

`event_proto` 的 wire 解析委托 `build_wire_event`/`build_wire_layer`，并捕获
`CatalogError` 转为 `ProtocolError(code, message, fatal=False)`：错误码、文案、
字段校验顺序、缺失字段与显式 `None` 的差异、`on=False` 语义与 `fatal=False`
全部保持。`build_studio_event`/`build_studio_layer` 复刻旧
`Engine.studio_*` 的本地试听语义。两个 profile 故意不统一：

- **wire 事件**：`event` 必须是当前瞬态事件，否则 `unsupported_name`/
  `unknown event`；`variant` 省略为 `'default'`，显式 `None`/非字符串/未知变体
  为 `unsupported_name`/`unknown event variant`；`intensity`/`pan` 省略取 0.6/
  0.0，显式布尔、非数字、`None`、非有限值或 `10**400` 均为 `bad_request`/
  `<field> must be a finite number`，有限数值按范围夹取；`seq` 省略为 `None`，
  显式值必须是 `[0, 2**53-1]` 内的整数（非 bool），否则 `bad_request`/
  `seq must be an integer in [0, 2**53-1]`。校验顺序为
  event → variant → intensity → pan → seq，未知额外键忽略。
- **wire 层**：先校验 `id`（非法为 `bad_request`/`invalid layer id`），再校验
  `on`（省略为 `True`，非 bool 为 `bad_request`/`on must be a boolean`）。`on=True`
  时依次校验 event → variant → intensity → pan，默认值 0.4/0.0，错误文案为
  `unknown layer event`/`unknown layer variant`/`* must be a finite number`，
  有限值夹取。`on=False` 时显式提供的 event/variant/intensity/pan 仍按同一顺序
  校验（显式 `None` 同样拒绝），通过后返回规范值
  `Layer(id, False, None, 'default', 0.0, 0.0)`；未提供字段不校验。
- **studio 事件**：默认 `intensity=1.0`、`pan=0.0`、无 `seq`；`str(event)` 与
  `str(variant or 'default')`，先校验 event/variant 再 `float()` 强转（接受
  bool 与数字字符串）并按 `max(0.0, min(1.0, ...))`/`max(-1.0, min(1.0, ...))`
  夹取。NaN、`+inf` 与 `'1e400'` 按旧方向夹到上界，`-inf`/`'-1e400'` 夹到下界。
  非法 event/variant 在任何数值转换前抛 `CatalogError`，因此即使传入
  `10**400` 也返回 `False` 而非溢出；event/variant 合法时 `float(10**400)`
  产生 `OverflowError` 并逃逸。
- **studio 层**：先按旧规则清洗/截断 id，清洗后为空抛
  `InvalidArgument('bad_request', 'invalid layer id')`；`on = bool(on)`；
  `on=False` 直接返回规范关闭层并完全忽略其余字段（包括非法 event/variant 与
  不可转换数值）；`on=True` 再校验 event/variant 并强转/夹取强度与声像。
  数值默认 1.0/0.0；`on=False` 的字段忽略与 wire profile 的显式字段校验保留
  差异。
- **Engine studio 入口**：`studio_event`/`studio_layer` 签名不变，调用目录
  builder；无 inbox 时在构建/强转前返回 `False`；`try` 同时覆盖 builder 与
  `inbox.put`，捕获 `(TypeError, ValueError)` 返回 `False`（`CatalogError`
  是 `ValueError` 子类），`OverflowError` 与其它异常逃逸；成功时仍投递
  `STUDIO_SESSION_ID = 0`，`studio_clear` 行为不变。

### Event/Layer 迁移与 pickle 兼容

- `Event`/`Layer` 的字段、字段顺序、冻结与哈希/相等性保持；`ds5.event_proto`、
  `ds5.event_synth` 与 `ds5.haptic_catalog` 暴露同一类对象。
- 类的 `__module__` 从 `ds5.event_proto` 变为 `ds5.haptic_catalog`；当前版本
  写入的 pickle 可正常往返并还原为同一类。历史 `ds5.event_proto` 模块路径的
  pickle 未作为长期持久化契约，若外部确有持久化需按显式迁移处理。
- 协议常量 `PROTOCOL_VERSION=1`、会话/超时/限流常量与 wire 消息格式不变；
  `event_proto` 的变体映射由目录派生但保留类型与顺序。

### 配方覆盖不变量与显式错误

- 合成器配方数值、算法与种子不变；`event_synth` 仍提供 `_TRANSIENT_BASE`/
  `_LAYER_BASE` 与 override 表，但导入时经 `build_recipe_tables(DEFAULT_CATALOG,
  ...)` 校验并生成 `(transient, layer)` 配方表；默认目录得到 46 个瞬态变体与
  5 个层变体配方。
- 精确覆盖不变量：每个目录事件在其 kind 的 base 表中恰好出现一次（缺失/多余
  均报错）；每个非 default 变体必须在 override 表中有显式键；default 变体不允许
  override（必须使用 base）；override 键必须是 `(event, variant)` 且 event/
  variant 合法；override 必须是映射，只允许对应 recipe 字段并校验有限性与范围
  （瞬态 dur/noise_tau > 0，noise_lo/noise_hi/noise_amp/attack/peak/grain_hz >= 0，
  grain ∈ [0,1]，width ∈ [0,0.25]，modes 三元组 freq >= 0/decay > 0；层
  lo/hi/amp >= 0，corr ∈ [0,1]，mods 二元组 rate >= 0/depth ∈ [0,1]）；允许显式
  空映射 `{}` 表示沿用 base 配方。所有问题聚合为一个 `RecipeCoverageError
  (ValueError)`，消息列出每个事件/变体；不能合并 override 时同样报错。
- 删除 `_GENERIC_RECIPE`、缺 base 时 `continue` 跳过与“回退首个变体”逻辑；
  新增可注入 `resolve_transient_recipe`/`resolve_layer_recipe`：未知事件（含非
  字符串或跨 kind 事件）为 no-op 返回 `None`；未知变体回退到目录声明的 default
  变体；目录声明但配方表缺失时抛 `RecipeCoverageError`（不再静默回退通用或首个
  配方）。省略 recipe 表时读取当前模块配方表，旧私有解析 wrapper 每次读取当前
  模块全局，保持测试 monkeypatch 语义。

### UI metadata 边界

- 新增 GTK-free `ui/haptic_metadata.py`，仅导入标准库与 `ds5.haptic_catalog`；
  持有与旧实现逐字/顺序一致的 `EVENT_LABELS`/`LAYER_LABELS`/`DEMO_SEQUENCES`。
- `validate_catalog(catalog=None)` 返回错误字符串列表（默认为空）：标签与目录
  双向覆盖（缺失/多余/空标签）、演示序列形状与偏移有限值、event/layer 引用与
  变体存在性、强度/声像有限且在范围内、layer_on id 非空且符合清洗/长度规则、
  layer_off 引用同序列 layer id、clear 载荷与未知动作类型，以及由
  `layer-{event}-{variant}` 生成 id 的唯一性与 32 字符长度限制。
- 运行时界面在标签缺失时仍回退原始事件名；`ui/haptic_page.py` 按
  `DEFAULT_CATALOG` 顺序绘制瞬态/层控件，handler 闭包捕获该事件变体元组并保留
  `default` 兜底，继续重导出旧 `EVENT_LABELS`/`LAYER_LABELS`/`DEMO_SEQUENCES`
  名称供兼容。

### 扩展点与未实现路线图项

四个 builder 是后续命令字段的唯一扩展接缝：未来若实现 ADR-0002/P0-04 的
`due_sample`/时间戳语义，或 ADR-0001/P1-05 的素材播放命令参数，应在目录/builder
与 wire/studio 两个 profile 中显式加入并复用同一校验路径，而不是在调用方复制
解析。ADR-0005 的蓝牙流边界与 ADR-0006 的运行状态投影不在本次改动范围内，事件
合成仍经既有 `HapticMixer`/`Engine` 路径输出，流报文、模式与只读投影视图不变。
本版仅在构建层预留该扩展点，未新增 `due_sample`、时间戳、素材加载/循环/变体/
语音池等字段或行为，也未实现 P1-05 与 P0-04。

## 实现状态与迁移结果（0.3.7）

- 已按本决策落地（`34955a6`）：新增 `ds5/haptic_catalog.py` 与
  `ui/haptic_metadata.py`；`event_proto` 变体表派生、解析委托 wire builder 并
  映射 `CatalogError → ProtocolError`；`event_synth` 导入时校验配方覆盖并新增
  显式 resolver；`engine.studio_*` 改用目录 builder；`ui/haptic_page.py` 迁移到
  目录顺序与元数据模块。
- 测试：新增 `tests/test_haptic_catalog.py`（21 项）与
  `tests/test_haptic_metadata.py`（6 项），补充 `tests/test_event_proto.py`、
  `tests/test_event_synth.py`、`tests/test_engine_debug_studio.py`、
  `tests/test_behavior_boundaries.py` 与 `tests/test_ui_logic.py`；完整测试
  1491 项通过，跳过 12 项均为环境相关（硬件/ALSA 4 项，无 PyGObject 环境另
  8 项托盘测试）。
- 行为保持：wire 协议错误码/文案/顺序/`fatal=False`/缺失与 `None` 差异、
  studio 试听强转与 `on=False`/溢出边界、session 0 与无 inbox 返回 `False`
  逐项保留；合法配方数值/算法/种子不变；baseline mixer 确定性字段一致；
  `tools/ds5_benchmark.py --mode boundary --strict` 通过；timeline golden 未改
  并通过。
- 未做项：P0-04/P1-05、`due_sample`/时间戳、波形素材与素材播放引擎；已知问题
  #11/#12/#13 未在本版修复；ADR 状态保持 Proposed，等待评审。

## 候选方案（未采用）

- 继续把变体表/值对象留在 `event_proto`，由 `event_synth` 与 UI 导入：目录、
  wire 校验与 studio 构建仍分散，默认值/范围与错误文案容易再次漂移，也无法让
  协议层之外统一复用目录。
- 把 wire 与 studio 合并成一套强转/拒绝规则：会改变 wire 对外错误契约或本地
  试听既有的 `float()`/NaN/`on=False` 行为，破坏向后兼容，故保留双 profile 并
  显式测试差异。
- 保留 `_GENERIC_RECIPE` 或首变体回退并仅打警告：目录新增事件或变体时可能
  静默播放错误配方，不符合“目录声明即必须有配方”的可验证不变量；改为导入期
  与解析期显式抛 `RecipeCoverageError`。
- 把中文标签与演示序列放进 `ds5/haptic_catalog.py`：会混合协议/合成叶子与界面
  展示数据，扩大依赖叶子职责；保留单独的 GTK-free `ui/haptic_metadata.py`。

## 验收标准（可测量）

- [ ] `ds5/haptic_catalog.py` 仅导入标准库；导入后无 `ds5.event_proto`/
  `ds5.event_synth`/`ds5.engine`/NumPy/SciPy/GI/UI 模块，API 测试断言。
- [ ] `DEFAULT_CATALOG` 精确包含 11/46 瞬态与 2/5 层事件及变体，顺序、默认值
  与范围与旧表一致；目录可变映射视图类型/顺序一致；`EventSpec`/`HapticCatalog`
  不可变/校验矩阵通过；`CatalogError` 子类继承 `ValueError`。
- [ ] wire builder 全目录合法输入与 `parse_command` 输出一致；错误码/文案/字段/
  校验顺序、缺失 vs 显式 `None`、`on=False` 显式字段校验、`10**400` →
  `bad_request`、`seq` 边界与额外键忽略全部有测试；`CatalogError` 精确映射为
  `ProtocolError(..., fatal=False)`。
- [ ] studio builder 保留默认 1.0/0.0、`str()`/`float()` 强转、bool/数字字符串、
  NaN/±inf 夹取方向、`on=False` 忽略字段、空 id `InvalidArgument`、非法名称先于
  `float()` 与合法名称整数 `10**400` 的 `OverflowError` 逃逸；`Engine.studio_*`
  的签名、无 inbox 先 `False`、builder 与 `inbox.put` 的 `(TypeError, ValueError)`
  捕获/`OverflowError` 逃逸/session 0/`studio_clear` 全部保持。
- [ ] `Event`/`Layer` 在三模块 identity 相同、字段/冻结/哈希/相等不变、当前
  pickle 往返一致，`__module__` 变化被记录；导入顺序无循环。
- [ ] `build_recipe_tables` 校验 base 精确覆盖、非 default 显式 override、
  default 禁止 override、键/字段/范围/空映射与聚合错误；删除 `_GENERIC_RECIPE`
  与静默回退；可注入 resolver 的未知事件 no-op、未知变体回退 default、声明变体
  缺配方抛 `RecipeCoverageError`；默认表 46/5 且数值/算法/种子不变。
- [ ] `validate_catalog(DEFAULT_CATALOG) == []`；双向标签覆盖、演示引用、生成层
  id 唯一/长度错误均被检出；metadata 导入隔离；`ui/haptic_page.py` 使用目录顺序、
  闭包变体与旧常量重导出。
- [ ] 完整测试、baseline 确定性字段、`tools/ds5_benchmark.py --mode boundary
  --strict` 与 timeline golden 通过；协议/合成/引擎/混合器/蓝牙流无行为变化。

## 不做范围

- 实现 P1-05 触觉素材播放引擎（素材加载/循环/淡入淡出/随机变体/优先级/语音池）
  或 P0-04 统一输出调度器（`due_sample`/时间戳/welcome/仲裁/延迟预算），以及
  ADR-0001 波形总线或 P0-01 全带宽波形直通。
- 修改 `PROTOCOL_VERSION`、wire JSON 字段/消息/限流/会话/租约、目录事件或变体
  集合、配方数值/算法/种子、合成器/混合器渲染、引擎循环、事件服务端行为。
- 修改 USB/IP、UAC、VHCI、蓝牙流/降采样/音频路由/校准/运行状态投影、CLI 或
  配置项；改变 UI 布局/控件交互或文案。
- 修复已知问题 #11/#12/#13；修改 `docs/roadmap-issues.md`；改写 ADR-0001/0002/
  0005/0006 的既有结论。

## 迁移与回退

- 迁移顺序：新增目录叶子与值对象 → `event_proto`/`event_synth` 重导出同一类
  → wire 解析委托 builder 并保留错误映射 → `event_synth` 覆盖校验与 resolver
  → `engine.studio_*` 迁移 → UI metadata 抽离与页面使用目录 → 测试与文档同步。
- 兼容面保留：`event_proto`/`event_synth` 的 `Event`/`Layer`/变体表/失败边界，
  `Engine.studio_event`/`studio_layer`/`studio_clear` 签名与 session 0，
  `ui.haptic_page` 的 `EVENT_LABELS`/`LAYER_LABELS`/`DEMO_SEQUENCES` 导出。
- 无协议/数据/配置格式迁移；回退可恢复迁移前模块（删除新模块并还原三处适配）
  ，但会回到目录/UI 元数据重复与静默配方回退；已有 pickle 的 `__module__` 变化
  需在回退时同时确认。ADR 状态保持 Proposed，等待评审。

## 风险与未验证项

- `Event`/`Layer` 的 `__module__` 迁移使新 pickle 使用新模块路径；旧
  `ds5.event_proto` 路径的持久化 pickle 未作为兼容契约验证，外部持久化场景需
  显式迁移或回退到旧模块。
- wire 与 studio 仍保留两套 profile；未来新增字段必须同时修改两个 builder 与
  对应测试，漏改一侧可能导致协议/试听语义再次分叉，当前由差异矩阵测试约束。
- 配方覆盖校验使新增目录事件/变体在缺 base 或 override 时于导入期或解析期显式
  失败，替代了旧的通用/首变体静默回退；依赖旧回退的自定义目录/配方实验需要
  补齐覆盖表并注入 resolver。
- `validate_catalog` 是构建/测试期检查而非运行时门禁；运行时界面仍对缺标签回退
  原始事件名；UI 元数据与目录的同步依赖测试维护。
- 未做实机音频/手柄输出或真实事件服务端压力验证；结论来自确定性单测、既有
  baseline/golden/benchmark 与协议边界测试，未测量新模块对 10 ms 块预算的影响。

## 参考

- `ds5/haptic_catalog.py`、`ds5/event_proto.py`、`ds5/event_synth.py`、
  `ds5/engine.py`、`ui/haptic_metadata.py`、`ui/haptic_page.py`
- `tests/test_haptic_catalog.py`、`tests/test_haptic_metadata.py`、
  `tests/test_event_proto.py`、`tests/test_event_synth.py`、
  `tests/test_engine_debug_studio.py`、`tests/test_behavior_boundaries.py`、
  `tests/test_ui_logic.py`、`tests/test_timeline_golden.py`
- `docs/adr/0001-haptic-waveform-bus.md`、
  `docs/adr/0002-latency-and-clock-contract.md`、
  `docs/adr/0005-bt-stream-pipeline-boundary.md`、
  `docs/adr/0006-runtime-status-projection.md`
- `docs/roadmap-issues.md`（仅关联说明，未修改）、提交 `34955a6`

## 勘误/更新（0.3.9，见 ADR-0016）

- **`Event.due_sample` 扩展点落地设计**：`Event` 末尾新增
  `due_sample: int | None = None`（保持位置参数兼容；类仍定义在
  `ds5/haptic_catalog.py`，冻结/哈希/相等语义不变）；`build_wire_event`
  新增 `due_sample=MISSING`，缺失或显式 `null` 视为 `None`，非 `None` 非法值
  返回 `ProtocolError('bad_request', 'due_sample must be an integer in
  [0, 2**53-1]', fatal=False)`；校验顺序固定为
  `event → variant → intensity → pan → seq → due_sample`（旧字段优先级与
  未知额外键忽略不变）；`build_studio_event`/`Engine.studio_event` 不变。详见
  [ADR-0016](0016-event-due-sample-capability-inbox-clock.md)。
- **旧 pickle 回落**：0.3.8 同模块路径写入的 5 字段 `Event` pickle 缺少
  `due_sample` 属性时回落类默认 `None`（`__new__` 5 字段 pickle 往返测试）；
  0.3.6 旧 `ds5.event_proto` 模块路径 pickle 仍不保证（本 ADR 原兼容说明保持）。
- **capability**：hello 可选 `capabilities: ["due_sample"]`、`parse_hello`
  忽略未知键并解析字符串列表（坏格式按空）；`make_welcome(..., capabilities=None)`
  仅非空时增加字段，默认/旧客户端 welcome 与 pong 形状逐字不变；
  `event_scheduler_enabled=False` 时服务端拒绝 due（非致命 `bad_request /
  due_sample is not enabled`，不入队、不消耗 token）；旧服务端无 capabilities
  时新客户端回退不发送 due。本 ADR 的目录/配方/UI 元数据/双 profile 结论与
  wire 旧字段契约保持不变。

## 实现注记（0.3.11）

- 本 ADR 预留的 `Event.due_sample` 扩展点已在 0.3.11 落地：`Event` 末尾追加
  `due_sample`、0.3.8 同模块旧 pickle 回落、wire 校验顺序
  `event → variant → intensity → pan → seq → due_sample` 与共享 catalog 构建
  均已实现，详见 [ADR-0016](0016-event-due-sample-capability-inbox-clock.md)
  的“实现状态（0.3.11，P0-04a）”；本 ADR 历史结论不变。
