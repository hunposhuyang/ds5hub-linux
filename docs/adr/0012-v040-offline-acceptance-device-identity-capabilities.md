# ADR-0012: v0.4.0 离线验收契约、P2-10 范围裁决与设备身份/能力模型

- 状态：Proposed
- 日期：2026-12-24
- 关联 ADR：ADR-0003 输出调度与来源仲裁、ADR-0006 运行状态只读投影与观察接口、
  ADR-0018 执行器响应校准模型与补偿位置
- 关联路线图：P2-10 多手柄与能力模型（本 ADR 裁决 0.4.0 范围）、P0-01~P2-09 的
  v0.4.0 验收口径、P1-06（身份复用）
- 决策者：评审通过（critic APPROVE，v10）

## 背景与问题

- 路线图 10 项 Issue 的原始验收标准普遍依赖真机测量、真机录制或双控制器实测；
  在本轮无人值守离线开发条件下，无法也不应伪造这些结果。需要先把 v0.4.0 的
  完成口径写死，避免把“离线通过”误读为“Issue 已完成”。
- P2-10（多手柄与能力模型）横跨设备身份、能力表、按设备 profile/校准隔离、
  多 Engine、多 Bridge/EventServer/音频卡路由等，一次性落地风险过大；需要明确
  拆分与 0.4.0 边界。
- 设备身份涉及隐私：USB serial/sysfs `uniq`、蓝牙 MAC 属于可识别标识；若直接
  落盘、进入文件名/JSON/日志/RuntimeStatus，会带来隐私与兼容问题。固件信息
  0x20 来源多样（USB live、BT 桥接 live/本地缓存、静态 `feature_cache.json`、
  合成零数据），必须明确哪些来源可用于校准 profile 匹配，避免把静态/合成数据
  当成真实固件指纹。
- 当前 `ds5/runtime_status.py` 的六视图与 `SCHEMA_VERSION=1` 已冻结；新增能力
  信息不能破坏现有投影形状，也不能在只读投影里引入 I/O 或锁。

本 ADR 只裁决 v0.4.0 的验收口径、P2-10 在 0.4.0 的 Stage A 范围，以及设备身份/
能力/固件快照的设计契约；不声称相关代码已在 Wave0 实现。实现按第 2 节（2.1/2.2
Stage A、2.3 Stage B/C 延期）与“验收标准（分层）”分阶段推进，Wave5（0.4.0）
做最终状态评审。

## 现状基线

- 当前（v0.3.8）`Engine` 为单控制器假设，没有设备身份存储、能力描述或固件快照
  对象；`ds5/device.py` 的 `HidDevice` 提供 `path`/`vendor`/`product`/`bus`/
  `name`/`uniq`/`virtual`/`hid_id` 与 `get_feature()`；`ds5/engine.py` 的
  `PadLink.get_feature()` 经 HIDIOCGFEATURE 读取 feature report。
- 蓝牙桥接 `ds5/bridge.py` 已有 `FEATURE_CACHE`（`ds5/usbip/feature_cache.json`）、
  `feature_cache`、`_local_features`、`get_feature_report()` 与
  `_synthetic_feature()`；0x20 静态缓存命中可用于虚拟 USB 特征读取，但当前没有
  “固件快照来源/是否可用于 profile”的区分。
- `ds5/calibrate.py` 的 `parse_info(raw)` 可解析 64 字节 0x20 固件信息报告。
- `ds5/runtime_status.py` 提供 `RuntimeStatus`、`RuntimeSources` 与
  `SCHEMA_VERSION = 1` 的六视图，要求只读、无缓存、不持锁、不 I/O。
- `docs/roadmap-issues.md` 的 P2-10 验收要求“两台控制器可同时连接并独立输出”
  与“能力表覆盖 DualSense/Edge 与 USB/BT”，均含真机/多设备项，当前未实现。
- 基线测量与确定性测试由 `tools/baseline_measure.py`、`tools/ds5_benchmark.py`
  驱动；本 ADR 不引用未产生的实测数字。

## 决策

### 1. v0.4.0 验收口径（全局）

- **v0.4.0 = offline foundation + opt-in 能力完成，不是 issue-complete**：
  - 默认行为与 v0.3.8 保持逐样本/逐字节一致；所有新能力通过配置开关显式启用。
  - 路线图 10 项 Issue 的每个“真机验收”checkbox 在 0.4.0 保持 `[ ]`；真机项
    必须由后续真机回归关闭，不得伪造实测或提前勾选。
  - 每个 Issue 在 `docs/roadmap-issues.md` 中新增“v0.4.0 状态”小节，分为
    “离线部分（已完成/目标）”“真机 pending（不勾选原 checkbox）”“延期项”。
  - 版本节奏固定为：Wave0 `0.3.9` → Wave1 `0.3.10` → Wave2 `0.3.11` →
    Wave3 `0.3.12` → Wave4 `0.3.13` → Wave5 `0.4.0`（收尾，无新功能）。
- 真机 pending 清单统一记录在路线图/CHANGELOG 与各 ADR 的 hardware pending
  验收小节中；典型项包括：P0-01 USB/BT 实录/素材/延迟；P0-02 BT A/B 与切默认；
  P0-03 USB/BT p50/p95 与 0x10 弱链路；P0-04 并发/内核 FF 实测；P1-05 真实素材
  USB/BT 听感/长跑/省电；P1-06 至少一台 DualSense 实测频响/补偿前后/热/削波；
  P1-07 真实 PipeWire 采集/端到端延迟/USB-BT/ALSA 回归/真实 pw-dump fixture；
  P1-08 真机同步阈值/45k-Opus 校准/长漂移；P2-09 真机模式字节 capture/共存；
  P2-10 双真实控制器。
- 默认配置与命令行/协议兼容：
  - 旧 `DEFAULTS` 16 键与旧构造签名、默认 argv、旧 golden、六视图、17 键
    `debug_metrics()`、9 键 `Bridge.observe()` 均保持不变。
  - 新增配置统一进入独立 `OPT_IN_DEFAULTS`/`CONFIG_SCHEMA`（详见 ADR-0015），
    默认不写入 `Config.data`。

### 2. P2-10 0.4.0 范围裁决

**0.4.0 只交付 Stage A：设备身份 + 能力表 + 只读发布**，不交付多实例运行。

#### 2.1 设备身份 `ds5/device_identity.py`（计划新增，仅标准库）

- `IdentityStore` 使用**加盐 HMAC-SHA256**生成设备身份键：
  - 盐保存在配置目录下，目录权限 `0700`、文件权限 `0600`；盐文件损坏时重命名为
    `.corrupt` 后新建，不静默复用坏盐。
  - `device_key` 为加盐 HMAC-SHA256 的截断结果，固定 **32 位十六进制字符串**
    （空身份为 `''`）。
  - 原始 serial / USB `uniq` / 蓝牙 MAC **不得**进入文件名、JSON、日志、异常
    文本或 RuntimeStatus；文件名只使用 `device_key`。
  - 身份来源：USB serial/sysfs `uniq`、蓝牙 MAC（规范化后）、虚拟桥接映射
    （物理 BT MAC → 虚拟 USB 身份）；无法确定时降级为 `source='unknown'`、
    `device_key=''`。
  - `device_capabilities_enabled=False` 时仍可按需生成身份供 P1-06 使用；身份
    生成不进入音频热路径。
- `BridgeIdentity`（不可变，**不含原始 MAC/serial**）字段：
  - `device_key`：32 hex 或 `''`；
  - `source`：`'bt_bridge_virtual_usb' | 'usb_serial' | 'bt_mac' | 'unknown'`；
  - `model`、`transport`、`link_kind`；
  - `virtual_busid`、`virtual_serial_present: bool`；
  - `firmware_fingerprint`：canonical 解析 0x20 字段的 SHA-256（或空串）。
- `BridgeBackend.identity_snapshot()` 返回上述不可变对象；原始物理 BT MAC 只保留
  在 `BridgeBackend` 私有属性；`Bridge.identity_snapshot()` 委托 backend。
  Engine 发现虚拟 USB `HidDevice.virtual=True` 时只读取活跃 `Bridge` 的快照；
  无活跃 Bridge → `source='unknown', key=''`。

#### 2.2 能力表 `ds5/capabilities.py`（计划新增，仅标准库）

- `DeviceCapabilities` 覆盖双型号 **DualSense `0x0CE6` / DualSense Edge `0x0DF2`**
  × 链路形态 **`usb_wired` / `bt_hid` / `bt_bridge_virtual_usb` / `unknown`** 的
  能力表；记录已采集的只读元数据与**缓存固件快照**，未知型号/链路降级为
  `unknown` 能力，不猜测。
- 能力字段（启用时固定键集合）：
  `schema, model, product_id, vendor_id, is_edge, link_kind, identity, firmware,
  haptic, audio, features, degraded`。`unknown` 时使用明确空值/文案。
- 固件快照 `FirmwareSnapshot` 增加 `source` 枚举与 `usable_for_profile: bool`：

  | `source` | 产生条件 | `fingerprint` | `usable_for_profile` |
  |---|---|---|---|
  | `usb_live_0x20` | USB 直连且 `dev.virtual=False`，`PadLink.get_feature(0x20,64)` 成功 | 解析后的 SHA-256 | `True` |
  | `bridge_live_0x20` | BT 桥接 `bt.get_feature(0x20)` live 读取成功 | 解析后的 SHA-256 | `True` |
  | `bridge_local_0x20` | 本次 backend 实例 live 读取成功后的本地缓存命中 | 解析后的 SHA-256 | `True` |
  | `static_cache` | 仅命中 `feature_cache.json` 静态缓存 | `''`（不解析为固件） | `False` |
  | `synthetic` | 零数据/合成特征（`_synthetic_feature`） | `''` | `False` |
  | `unknown` | 无读取/读取失败/未就绪 | `''` | `False` |

- 采集与缓存生命周期：
  - USB 直连：Engine 在 `PadLink` 建立后的控制线程生命周期调用一次
    `PadLink.get_feature(0x20, 64)`，经 `calibrate.parse_info()` 解析为
    `FirmwareSnapshot(source='usb_live_0x20')`；失败 → `unknown`。
    **PadLink 仅对 `dev.virtual=False` 调用 0x20 读取**；虚拟 USB 不重复读取，
    使用 Bridge 快照（测试断言 virtual 分支零调用）。
  - BT 桥接：`BridgeBackend` 在现有 `get_feature_report(0x20)` 缓存/代理命中时
    解析一次并更新 `self._firmware_snapshot`（live 读取成功记为
    `bridge_live_0x20`；同实例缓存命中保持 `bridge_local_0x20`），不新增额外 HID
    轮询；`Bridge.firmware_snapshot()` 只读缓存返回不可变对象。
  - 静态 `feature_cache.json` 0x20 命中一律 `source='static_cache'`，不产生
    `fingerprint`、不可用于 profile 匹配；`_synthetic_feature` 零数据记为
    `synthetic`，同样不可用。
  - live 读取失败/长度 `<64`/首字节 ≠ `0x20` → `unknown`/`usable_for_profile=False`，
    不抛异常。
  - 设备断连/新设备/backend 重建：清空 `_firmware_snapshot` 与 `_local_features`。
- RuntimeStatus 只读发布：
  - 新增可选 `RuntimeSources.capabilities` provider；`device_capabilities_enabled=False`
    时不新增任何 key，六视图与 `SCHEMA_VERSION=1` 不变；开启时仅以条件字段发布
    能力模型。
  - provider 只读 Engine 已发布的不可变快照：**不 I/O、不加锁、不阻塞音频线程**；
    `from_engine_like()` 兼容无 capabilities 的 fake。
  - 不泄露原始 `uniq`/serial/MAC；隐私测试断言 identity/RuntimeStatus/日志文本
    不含原始标识。
- 固件指纹映射（与 ADR-0018 一致）：`device_key` = 32 hex（HMAC-SHA256 截断）；
  `firmware_fingerprint` = canonical 解析 0x20 字段的 SHA-256（或空）；仅
  `usable_for_profile=True` 的来源参与 P1-06 profile 匹配。

#### 2.3 明确延期：Stage B / Stage C（v0.5.x）

- **Stage B（延期 v0.5.x）**：按设备 profile/校准隔离、设备选择器。
- **Stage C（延期 v0.5.x）**：多 Engine/每设备锁、Bridge busid/port、
  EventServer 端口、音频卡身份匹配、AudioRouting primary、双假设备测试矩阵。
- 以下为 v0.5.x 的**文件级改造清单与双假设备测试矩阵**，仅作为设计记录，
  **不在 0.4.0 执行**；双控制器真机验收保持 pending。
- 0.4.0 不提供按设备切换的 UI/CLI/配置键；单手柄 API/配置/CLI 兼容保持。

**Stage B/C 文件级改造清单（v0.5.x，非 0.4.0）：**

| 文件 | 改造要点 |
|---|---|
| `ds5/device_identity.py` | `IdentityStore` 增加 `profile_key(identity, transport)` 与多身份缓存；盐目录 0700/文件 0600 |
| `ds5/config.py` | 新增（v0.5.x 才加入默认/schema）`device_select=''`、`device_profile_enabled=False`、`device_lock_mode='global'|'per_device'`、`bridge_busid='1-1'`、`bridge_port=3240`、`event_port=27832`（或 0 自动）、`audio_routing_primary=''` |
| `ds5/engine.py` | `device_selector`/`instance_key`/`lock_mode`；每设备锁文件（默认仍全局锁）；`_pick_device` 按身份过滤；`_open_audio` 按身份匹配音频卡；`_sync_mic` 每设备 sink 名；仅 primary 拥有 `AudioRouting`/默认输出；校准会话/历史按设备隔离；Studio session 0 绑定本 Engine inbox/mixer |
| `ds5/bridge.py` | `Bridge` 支持 `bt_device`/`uniq` 选择器、`busid`、`port`、`source_identity`；物理 USB 冲突按目标设备判断；`_start_server` 传 `busid`；`BridgeBackend` 暴露 origin identity 与缓存固件；`stop_all` 仅作用于本实例；每实例 hidden/grabbed/driver 状态 |
| `ds5/usbip/server.py`、`ds5/usbip/vhci.py` | `port`/`busid` 参数化；detach 精确到 `(busid, port)`，避免全局 `1-1` 竞争 |
| `ds5/event_server.py`、`ds5/event_proto.py` | `port` 配置（0=自动，记录实际端口）；每 Engine 独立 inbox/mixer；可选 device/session 路由；Studio session 0 隔离；全局限流按多 server 重做 |
| `ds5/audio_routing.py` | 共享协调器 primary；仅 primary 负责 baseline/默认输出恢复/虚拟 mic claim；claim 名按设备隔离；非 primary 不写默认输出；monitor plan 按目标 sink |
| `ds5/audio.py`、`ds5/audio_backend.py` | `list_dualsense_cards` 返回 USB 路径/序列号匹配键；`_open_audio` 按身份匹配卡；`find_sink_for_card`/`_find_pw_node_for_card` 使用完整卡标识；纯 PW 多卡布局查询 |
| `ds5/calibrate.py` | 校准历史键迁移为身份哈希（保留旧 raw serial 读取兼容/迁移）；每设备历史隔离；校准会话/feature 访问串行化 |
| `ds5/haptic_mixer.py`、`ds5/event_proto.py` | 每 Engine 独立 mixer/player；共享 EventServer 时 session/device 作用域；每设备 voice 预算；全局限流重做 |
| `ui/*`、`ds5/cli.py`、`ds5/runtime_status.py` | 设备选择器、每设备 status/capabilities、多设备列表、`ds5ctl --device`；默认单设备 UI 保持不变 |

**双假设备测试矩阵（v0.5.x 离线目标，非 0.4.0）：**

| 场景 | 假对象/注入 | 断言 |
|---|---|---|
| 两个 Engine 同进程不同设备 | 临时 sysfs 两个 hidraw（USB + BT/虚拟），fake `PadLink`/backend/audio | 锁文件不同、均启动、输出互不影响；同设备第二实例被拒绝 |
| 设备选择器 | `connection` + `device_select` 组合 | 只选匹配身份；无匹配保持等待不误选 |
| 两个 Bridge | 假 BT、假 `UsbipServer`/`vhci`、`port=0`/显式端口、busid `1-1`/`1-2` | server 绑定不同端口；attach/detach 精确；互不清理；物理 USB 阻止按目标判断 |
| 两个 EventServer | 两个 inbox/mixer、端口 0 自动 | 端口不冲突；`status.port` 正确；Studio session 0 互不串扰 |
| 音频卡身份匹配 | 两张同型号卡、sysfs 路径不同 | 每 Engine 选对卡；重复占用被拒绝或报错 |
| `AudioRouting` primary | 两个共享 routing/协调器 | 仅 primary 写默认输出/恢复；非 primary claim 不覆盖；虚拟 mic 名称隔离 |
| profile/校准隔离 | 两个身份键、两个历史/profile | 保存/加载互不串读；冲突 profile 拒绝；原始 serial/MAC 不出现在文件名/状态 |
| 双假设备压力 | 两 Engine 同时 10ms 块、事件/素材并发 | 无锁序死锁、无共享状态踩踏、CPU/内存预算有界 |

真实双控制器（USB+BT 混合、真实默认输出切换、真实 vhci、真实校准协议）单独列为
**hardware milestone pending**。

## 验收标准（分层）

### 离线验收（0.4.0 目标，Wave2（0.3.11）实现后评审）

- [ ] `ds5/device_identity.py`/`ds5/capabilities.py` 仅依赖标准库；导入不引入
  engine/bridge/audio/UI。
- [ ] 身份：USB serial/`uniq`、BT MAC、虚拟桥接映射、unknown 降级测试；盐目录
  `0700`/文件 `0600`；损坏盐重命名 `.corrupt` 后新建；原始 serial/MAC 不出现
  在文件名、JSON、日志、异常文本与 RuntimeStatus。
- [ ] `BridgeIdentity` 字段/不可变性/来源枚举测试；`Bridge.identity_snapshot()`
  委托；虚拟 USB 仅读取活跃 Bridge 快照，无 Bridge → unknown。
- [ ] `DeviceCapabilities` 双型号（0x0CE6/0x0DF2）× 四种链路形态表测试；unknown
  降级；启用时固定键集合，关闭时 RuntimeStatus 零新增 key。
- [ ] `FirmwareSnapshot.source → usable_for_profile` 映射表测试；静态
  `feature_cache.json` 命中仍 unknown/不可用；合成零数据不可用；live 读取成功才
  生成 fingerprint；读取失败/短数据/坏首字节收敛为 unknown 不抛异常。
- [ ] `PadLink.get_feature(0x20,64)` 仅 `dev.virtual=False` 调用；虚拟分支零调用
  断言；BT 缓存命中不新增额外 I/O。
- [ ] 断连/新设备/backend 重建清空固件快照与 `_local_features`。
- [ ] 隐私测试：identity/RuntimeStatus/log 文本不含原始 MAC/serial；RuntimeStatus
  能力投影无 I/O、无锁、不阻塞音频线程。
- [ ] `device_capabilities_enabled=False` 时六视图/`SCHEMA_VERSION=1` 与旧测试
  逐字段不变；`haptic_compensation_enabled=True` 时身份仍可生成（不依赖 capabilities
  开关）。
- [ ] 默认路径、旧 golden、既有测试套件与 baseline 确定性字段无回归。

### 真机验收（hardware pending，0.4.0 不勾选）

- [ ] 双真实控制器（DualSense/Edge，USB/BT 混合）同时连接并独立输出触觉/音频
  （P2-10 原验收，Stage C 后在真机回归关闭）。
- [ ] 真实设备 0x20 固件读取、断连重连与固件指纹变化在真实手柄上验证。
- [ ] 真机能力表覆盖与降级行为确认（Edge 特有按键/触觉/音频能力）。

## 迁移与回退

- 默认 `device_capabilities_enabled=False`：不发布 capabilities 字段、不改变
  RuntimeStatus/CLI/UI/协议；身份模块对旧路径无影响。
- P1-06 在 `haptic_compensation_enabled=True` 时可独立按需生成 `device_key`，
  不依赖 capabilities 开关；未来若关闭补偿则完全不触发身份 I/O。
- 身份存储是新增路径，无旧数据迁移；损坏文件/盐采取隔离重建而非覆盖。
- Stage B/C 延期，不引入多实例配置/CLI 兼容负担；未来落地需另立增量 ADR 或
  本条修订，并保持单手柄默认路径兼容。

## 风险与未验证项

- HMAC 盐丢失会改变 `device_key`，导致已有 P1-06 profile 失效；需在文档中写明
  盐备份/重建语义（profile 不自动迁移）。
- 虚拟 USB 场景下 Bridge/Engine 生命周期竞态可能造成短暂 `unknown`；通过只读
  快照与降级文案处理，不阻塞音频线程。
- `feature_cache.json` 与真实固件可能不一致；本决策禁止把静态缓存用于 profile
  匹配，但真机仍可能出现“缓存有数据、live 不可读”的降级路径，需真机确认体验。
- P2-10 的 Stage B/C 未实现，多控制器真机行为完全未知，0.4.0 不得宣称支持。
- 本 ADR 无实测数据；所有硬件数值/双控制器结论均待真机验证。

## 参考

- `ds5/device.py`（`HidDevice`、`virtual`、`get_feature`）、`ds5/calibrate.py`
  （`parse_info`）、`ds5/bridge.py`（`FEATURE_CACHE`、`feature_cache`、
  `_local_features`、`get_feature_report`、`_synthetic_feature`）
- `ds5/runtime_status.py`（`RuntimeStatus`、`RuntimeSources`、`SCHEMA_VERSION`）
- 计划新增：`ds5/device_identity.py`、`ds5/capabilities.py`
- `docs/adr/0003-output-arbitration.md`、`docs/adr/0006-runtime-status-projection.md`、
  `docs/adr/0018-actuator-response-calibration.md`
- `docs/roadmap-issues.md`（P2-10 与全局验收口径）

## 实现状态（0.3.11，Stage A 离线完成）

- **设备身份（`ds5/device_identity.py`，仅标准库）**：`IdentityStore` 32 字节
  盐，目录 `0700`/文件 `0600`，损坏盐重命名 `.corrupt` 隔离后新建；加盐
  HMAC-SHA256 生成固定 32 hex `device_key`；USB serial/sysfs `uniq`、BT MAC 与虚拟桥接映射
  规范化；原始 serial/uniq/MAC 不进入文件名、JSON、日志、异常文本或
  RuntimeStatus；`FirmwareSnapshot` 带 `source → usable_for_profile`/指纹映射
  （仅 live 来源可用）；不可变 `DeviceIdentity`/`BridgeIdentity`（不含原始标识）。
- **能力表（`ds5/capabilities.py`，仅标准库）**：DualSense `0x0CE6`/Edge
  `0x0DF2` × `usb_wired`/`bt_hid`/`bt_bridge_virtual_usb`/`unknown` 能力表，
  启用时固定键集合，未知型号/链路显式降级 `unknown`；导入不引入
  engine/bridge/audio/UI。
- **只读发布（`ds5/runtime_status.py`）**：新增可选
  `RuntimeSources.capabilities`，开启 `device_capabilities_enabled` 时在
  `/overview`、`/debug` 增加条件 `capabilities` 字段；默认关闭时六视图与
  `SCHEMA_VERSION=1` 不变；provider 只读已发布不可变快照，无 I/O、无锁、
  不阻塞音频线程；`from_engine_like()` 兼容无 capabilities 的 fake。
- **Bridge 固件/身份（`ds5/bridge.py`）**：`BridgeBackend` 区分 0x20 的
  `usb_live_0x20`/`bridge_live_0x20`/`bridge_local_0x20`/`static_cache`/
  `synthetic`/`unknown` 来源；静态缓存/合成零数据不产生可用指纹，live 短/坏
  数据降级 `unknown`，关闭/停止时清理快照与 `_local_features`；
  `identity_snapshot()`/`firmware_snapshot()` 不含原始标识，`Bridge` 委托
  backend，`Bridge.observe()` 9 键不变。
- **Engine 生命周期（`ds5/engine.py`）**：控制线程发布不可变能力快照；USB
  直连仅对非虚拟 `PadLink` 做一次 0x20 live 读取，虚拟 USB 只读活跃 Bridge
  快照（零物理 feature 调用）；断连清理快照；开关关闭不新增 RuntimeStatus
  key；`haptic_compensation_enabled=True` 时可独立生成身份（不依赖
  capabilities 开关）；隐私测试断言原始标识不泄露。
- **测试**：新增 `tests/test_device_identity.py`、
  `tests/test_device_capabilities.py`、
  `tests/test_bridge_firmware_identity.py`、`tests/test_wave2_integration.py`
  （13 项）；追加 `tests/test_engine.py`、`tests/test_runtime_status.py` 等；
  全量 unittest **1763 tests OK（skipped=4）**，默认关闭路径/旧六视图/旧键
  无回归。
- **范围与 pending**：Stage A（身份/能力表/固件快照/条件 RuntimeStatus 发布）
  离线完成；**Stage B/C 仍延期 v0.5.x**，0.4.0 不提供多手柄同时运行；双真实
  控制器（USB/BT 混合）、真实 0x20 固件读取/断连重连/指纹变化仍为 hardware
  pending；本 ADR 状态保持 Proposed，原验收 checkbox 保持 `[ ]`。

## 实现状态（0.4.0，Wave5 最终状态）

- **Stage A 离线完成（0.3.11）**：设备身份/能力表/固件快照/条件 RuntimeStatus
  发布已按本 ADR 落地，默认 `device_capabilities_enabled=False`，旧六视图/
  `SCHEMA_VERSION=1`/旧键保持不变；详细实现与测试见上节“实现状态（0.3.11，
  Stage A 离线完成）”。Wave5 只读审计确认默认路径/旧配置/旧 RuntimeStatus/
  Bridge schema 无回归。
- **Stage B/C 明确延期 v0.5.x**：按设备 profile/校准隔离、设备选择器、多
  Engine/每设备锁、Bridge busid/port、EventServer 端口、音频卡身份匹配、
  AudioRouting primary 与双假设备测试矩阵均不在 0.4.0 执行；0.4.0 不提供
  多手柄同时运行，单手柄 API/配置/CLI 兼容。
- **真机 pending（0.4.0 不勾选）**：双真实控制器（DualSense/Edge，USB/BT
  混合）同时连接并独立输出触觉/音频；真实设备 0x20 固件读取/断连重连/指纹
  变化；真机能力表覆盖与降级行为确认。
- **状态**：本 ADR 保持 Proposed；原离线/真机验收 checkbox 全部保持 `[ ]`；
  0.4.0 = offline foundation + opt-in，不是 issue-complete。
