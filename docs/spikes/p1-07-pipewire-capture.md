# P1-07 PipeWire 采集调研记录（spike）

- 日期：2026-12-24
- 状态：研究记录（部分只读验证完成；按应用/Wine 未实现；真机 4 声道/延迟 pending）
- 关联 ADR：ADR-0017 低延迟采集策略与纯 PipeWire 监听、ADR-0007 默认输出
  所有权收敛与音频路由边界、ADR-0002 延迟预算与样本时钟契约
- 关联路线图：P1-07 低延迟采集与接入

## 1. 范围与边界

本记录汇总 0.3.12（P1-07 离线部分）期间对 PipeWire 采集接口的只读调研
事实，并列出后续真机 PoC 门禁。**按应用/流采集与 Wine/Proton 插件仅作
研究记录，未实现，不纳入 0.4.0 功能完成**；本文不声称任何未实测的数字、
权限结论或兼容性结论。

已落地的代码仅覆盖 opt-in 采集策略与纯 PipeWire sink 监听（见
ADR-0017 与 `ds5/audio_capture.py`/`ds5/audio.py`），不包含按应用捕获。

## 2. 本机只读验证事实

验证环境：Linux，PipeWire 1.6.12（`pipewire --version` 显示编译/链接
libpipewire 1.6.12）。仅执行只读元数据查询与短时 `pw-cat` 记录输出；
未修改系统配置、未创建 PipeWire/WirePlumber 配置文件、未注入任何游戏进程、
未使用 root。本机只有 2 声道 sink，没有 DualSense 4 声道 sink。

### 2.1 `pw-dump` 结构

`pw-dump` 顶层为 JSON 数组，元素为 PipeWire 对象。本机观察到的相关字段：

- WirePlumber 默认输出 metadata 对象：
  - `type` 为 `PipeWire:Interface:Metadata`；
  - `props["metadata.name"]` 为 `"default"`；
  - `metadata` 数组项包含
    `{"key": "default.audio.sink", "value": {"name": "<node-name>"}}`。
  - 该键的 `value` 实测是 JSON 对象 `{"name": "<node-name>"}`（不是纯
    字符串）；`ds5/audio.py` 的 `pw_default_sink` 以该结构为准，并兼容
    JSON 字符串值与纯字符串值，解析失败返回 `None`。
- Audio/Sink 节点对象：
  - `type` 为 `PipeWire:Interface:Node`；
  - `info.props["media.class"] == "Audio/Sink"`；
  - `info.props["node.name"]` 为节点名；
  - `info.props["audio.channels"]` 为声道数（本机为 2）；
  - `info.props["audio.position"]` 为声道位置（本机为 `[ FL, FR ]`）。
  - `pw_sink_layout` 从上述两个字段解析 `channels`/`channel_map`；本机
    两个 sink 均为 2 声道，未验证 4 声道或未知布局的真实节点。

以上结构已据此写入离线测试 fixture（`tests/test_pw_monitor.py`），但
**真实 `pw-dump` 全量 fixture 固化仍 pending**（当前 fixture 为按观察
schema 构造的合成数据）。

### 2.2 2 声道 `pw-cat` 命令接受性

本机 `pw-cat --help` 提供 `-P/--properties`、`--latency`、`--target`。
下列 2 声道命令实测被接受，并在 timeout 终止前产出原始 f32 数据：

```text
pw-cat --record --raw --format=f32 --rate=48000 --channels=2 \
  --channel-map=FL,FR --latency=20ms -P stream.capture.sink=true \
  --target=<sink-node-name> -
```

即纯 PipeWire sink 监听使用节点名直接作为 `--target`、通过
`-P stream.capture.sink=true` 捕获 sink 的策略在 2 声道场景成立；旧非
pure `pw-cat` 命令（不带 `-P`、目标为旧 monitor 源名）保持不变。
`--latency=20ms` 与默认采集延迟配置一致。

### 2.3 未验证/待真机项（pending）

以下均未在本机验证，不能由 2 声道结果外推：

- 4 声道 DualSense sink 的节点布局（`audio.channels`/`audio.position`）
  与 `--channels=4 --channel-map=FL,FR,RL,RR` 的真实接受性；
- 真实端到端采集延迟基线（本机未测量延迟数值，ADR-0017 也未预设目标）；
- 纯 ALSA、纯 PulseAudio 与 PipeWire-Pulse 环境下的真机回归；
- 真实 `pw-dump` fixture 固化与不同 WirePlumber/PipeWire 版本的
  metadata/节点字段差异；
- USB/BT 两条输出路径上的采集延迟与同步表现；
- 非 DualSense 2 声道以外的布局、未知 layout 拒绝下混的真机握手。

## 3. 按应用/流采集（仅研究记录，未实现）

以下仅作为后续调研方向，**当前代码未实现按应用或流捕获，也未实现
Wine/Proton 插件**；按应用可行性、权限模型与兼容性限制均为 pending
（未验证），不构成任何功能承诺：

- 可能的元数据/流属性方向：PipeWire metadata 与 stream/node 属性可用于
  识别客户端与应用归属，进而在原理上定位单个流；需要进一步核实不同
  WirePlumber 版本的属性稳定性与权限模型。
- 可能的 Wine/Proton 方向：是否能在宿主或兼容层映射应用音频流，需要
  单独调研；不依赖特定游戏专有 SDK，也不改变“不支持的应用/非 PipeWire
  环境”的既有降级能力。
- 权限与兼容性限制：不同发行版、沙箱（Flatpak/Snap）、远程 PipeWire
  (`PIPEWIRE_REMOTE`)、WirePlumber 配置的可见性/可捕获性均未知，当前
  没有结论，不能宣称可行或已支持。
- 不在 0.4.0 范围：按应用/Wine 未来若推进，需先产出真机 PoC 结论与独立
  ADR，不扩展现有默认路径，也不替换 legacy 回退。

## 4. 后续真机 PoC 门禁

后续任何真机 PoC 必须满足以下门禁，再更新 ADR/golden/文档：

1. **只读采集一次元数据**：在每个目标环境运行一次只读 `pw-dump`/
   `pw-cli` 信息采集，记录 PipeWire/WirePlumber/内核与桌面环境版本，
   保存脱敏后的结构样本；不在运行时反复轮询重型 dump。
2. **不创建系统配置**：不写入 `/etc`、用户 WirePlumber/PipeWire 配置或
   系统服务；只使用命令行只读查询与临时/内存态采集。
3. **不注入游戏进程**：不向游戏或 Wine/Proton 注入库、不做 LD_PRELOAD/
   调试附加；只从外部观察/捕获公开节点与流。
4. **不需要 root**：只读元数据与用户会话内的 2ch/4ch 采集按非 root 执行；
   若某环境确实需要额外权限，先记录并评审，不默认提权。
5. **验证项**：4 声道 DualSense sink 布局与 `pw-cat` 接受性（捕获真实原始
   数据）；未知/2 声道 DualSense 拒绝下混；端到端延迟基线测量方法先确定
   再记录数值（不预设达标值）；纯 ALSA/Pulse/纯 PipeWire 回归；USB/BT
   输出延迟。
6. **如实记录**：若真实命令/属性与候选 argv 不符，按实测更新 golden 与
   ADR；不得伪造结果或把未测项写成已完成；4 声道与延迟未实测前保持
   pending，原验收 checkbox 保持 `[ ]`。

## 5. 结论

- 2 声道纯 PipeWire sink 监听的 `pw-dump` metadata/节点字段读取与
  `pw-cat` 命令已在本机 PipeWire 1.6.12 只读验证；离线策略/目标解析/
  MicBridge/Engine 接线与测试已完成（默认 `audio_capture_backend='legacy'`）。
- 4 声道 DualSense、真实端到端延迟、纯 ALSA/Pulse 回归与真实 `pw-dump`
  fixture 固化仍为 pending。
- 按应用/流与 Wine/Proton 插件未实现，仅研究记录，不纳入 0.4.0 功能完成。
