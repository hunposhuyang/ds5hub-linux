# ADR-0017: 低延迟采集策略与纯 PipeWire 监听

- 状态：Proposed
- 日期：2026-12-24
- 关联 ADR：ADR-0002 延迟预算与样本时钟契约、ADR-0007 默认输出所有权收敛与
  音频路由边界、ADR-0015 蓝牙高质量降采样器/延迟遥测/配置边界
- 关联路线图：P1-07 低延迟采集与接入、P0-03 低延迟与缓冲工程
- 决策者：评审通过（critic APPROVE，v10）

## 背景与问题

- 当前系统音频监听 `MonitorTap` 默认走 Pulse `parec`（20 ms 采集 + 10 ms
  process-time）或旧 `pw-cat` 回退，`MicBridge` 的采集路径与输出 backend
  耦合（Pulse 输出 backend 下 `capture_backend='pwcat'` 被旧 guard 拒绝）；
  `audio.py` 缺少纯 PipeWire 的默认 sink/布局解析；`PipeWireBackend.sink_channels`
  固定返回 2，不能用于 DualSense 4 声道监听判断。
- 直接启用纯 PipeWire 监听会改变默认行为与输出 backend 选择；必须明确
  `audio_capture_backend` 只控制采集/监听，不改变播放/`AudioRouting`，legacy
  默认路径逐字保持；4 声道下混/2 声道回退与失败文案要和 ADR-0007 一致。
- `MonitorTap` 旧 `.monitor` 后缀规则、默认 sink 来源、`Engine` 的
  `_try_open_monitor`/`_refresh_tap_if_needed` 比较逻辑与 `MicBridge` source
  解析分散，若 open 与 refresh 使用不同目标表达式会反复重开或采错设备。
- 本机只有 2 声道 PipeWire sink 可验证；4 声道 DualSense/真实端到端延迟
  必须标明 hardware pending，不能用猜测的字段或伪造结果。

本 ADR 冻结采集策略、纯 PipeWire 目标/布局/argv、Engine open/refresh 同源
规则、MicBridge 纯 PW 可达性与本地已做只读验证的范围；不声称代码已实现。

## 现状基线

- `ds5/audio_backend.py`：`AudioBackend`/`PulseBackend`/`PipeWireBackend`/
  `AlsaBackend`；`PipeWireBackend.open_monitor` 在有 Pulse 时委托 Pulse，否则
  抛旧 capability reason；`PulseBackend.open_monitor` 为 `parec` +
  `fallback=False`；`PipeWireBackend.sink_channels` 返回 2。
- `ds5/audio.py`：`MonitorTap` 以 `sink` 参数自动追加 `.monitor`；`_spawn_parec`
  带 `--latency-msec=20`/`--process-time-msec=10`；`_spawn_pwcat` 带
  `--latency=20ms`；`resolve_monitor_plan(sink, default_sink, sink_channels)` 中
  sink 仅在等于 default 时生效；`pulse_sink_channels(sink_name, default=2)`；
  `DEFAULT_4CH_CHANNEL_MAP` 固定 4ch `FL,FR,RL,RR`；尚无 `pw_default_sink`/
  `pw_list_sinks`/`pw_sink_layout`/`pw_sink_node_id`。
- `ds5/mic.py`：`MicBridge` 旧 `capture_backend`（auto/parec/pwcat）与
  `backend_obj.name == 'pulse'` guard；旧 argv 默认 parec 20/10、pwcat 无
  `--latency`；无 `capture_policy`/`source_pipewire`。
- `ds5/engine.py`：`_try_open_monitor`/`_refresh_tap_if_needed`/`_sync_mic`
  使用旧 `backend.capability('monitor')`、`backend.sink_channels()`、
  `AudioRouting` snapshot、`resolve_monitor_plan`、`backend.find_source(card)`。
- `ds5/audio_probe.py`：`capabilities` 含 `output`/`virtual_mic`/旧 `monitor`
  等键；旧 `monitor` 键的值/文案/键保持不变，尚无纯 PW 能力键；
  `envcheck` 默认不显示纯 PW 开箱即用。
- `ds5/audio_capture.py` 不存在；`audio_capture_backend`/`audio_capture_sink`/
  `audio_capture_latency_ms`/`audio_capture_process_time_ms` 未实现（配置见
  ADR-0015）。
- 本机只读验证环境：PipeWire 1.6.12；`pw-dump` 元数据键为
  `default.audio.sink`，值为 `{"name": "<node-name>"}`；Audio/Sink 节点
  `info.props` 含 `audio.channels`（整数）与 `audio.position`（如
  `"[ FL, FR ]"`）；2 声道命令
  `pw-cat --record --raw --format=f32 --rate=48000 --channels=2
  --channel-map=FL,FR --latency=20ms -P stream.capture.sink=true
  --target=alsa_output.pci-0000_13_00.6.analog-stereo -` 实测退出/输出正常
  （timeout 终止时已产出原始 f32 数据），属性写法被接受。4 声道 DualSense
  sink 本机不可用，4ch 真机 pending。

## 决策

### 1. 职责边界与模块

- `select_backend()` **只负责输出 backend**（保持现有 Pulse → PipeWire →
  ALSA 选择逻辑不变）；`audio_capture_backend` 只控制**采集/监听**，不改变
  播放命令、`AudioRouting` 或 `PipeWireBackend.default_sink/list_sinks/
  set_default_sink/sink_channels` 的旧行为。
- 计划新增 `ds5/audio_capture.py`（仅标准库）作为采集策略/目标/计划/argv
  单一来源：
  - policy `audio_capture_backend`：`'legacy' | 'auto' | 'pulse' | 'pipewire'`，
    默认 `'legacy'`；
  - `AudioTuning` 值对象统一 output/capture latency/process/sink，由 Engine
    从 Config 构造并传入 backend/MonitorTap/MicBridge；外部显式构造参数优先，
    旧测试签名兼容；
  - 不引入 `CaptureSource` 抽象（MonitorTap 与 MicBridge 生命周期差异大；只抽
    纯策略/计划/argv；未来 libpipewire 另立 ADR）。
- 默认 argv 逐字保持：
  - PwOut：`--latency=20ms` / `--latency-msec=20 --process-time-msec=10`
    （Pulse process 仍按 `10 if latency==20 else max(1, latency//2)`）；
  - MonitorTap：parec 20/10、pwcat `--latency=20ms`；
  - MicBridge：parec 20/10、pwcat 默认无 `--latency`（仅非 20 时在 `--target`
    前插入）。

### 2. 后端接口：capability / open policy

- `AudioBackend.monitor_policy_capability(policy)`：
  - `legacy` → `probe.capability('monitor')`（旧键/文案/值不变）；
  - `pulse` → `probe.capability('monitor')`；
  - `pipewire` → `probe.capability('monitor_pipewire')`（新键）；
  - `auto` → `pulse` 或 `monitor_pipewire` 任一可用则 ok，reason 聚合。
- `AudioBackend.open_monitor_policy(sink=None, *, policy='legacy', tuning=None,
  default_sink='')`：
  - `legacy`：**直接调用现有 `self.open_monitor(sink)`**，逐字节保持旧行为：
    - `PulseBackend.open_monitor()` 仍是 `parec` + `fallback=False`（现有测试
      精确不变）；
    - `PipeWireBackend.open_monitor()` 仍是旧“有 Pulse 则委托 Pulse，否则抛旧
      capability reason”，纯 PW 默认不启用；
    - `AlsaBackend.open_monitor()` 仍抛旧错误。
  - `PulseBackend`：`pulse` → `open_pulse_monitor_policy(...)`（Pulse parec）；
    `pipewire` → `open_pure_pipewire_monitor(...)`；`auto` → 先 Pulse 计划，
    启动失败且 `monitor_pipewire` 可用则**一次**跨模式回退纯 PW，否则抛原
    Pulse 错误。
  - `PipeWireBackend`：`legacy` → 旧 `open_monitor(sink)`；`pulse` →
    `open_pulse_monitor_policy(...)`（**不**把原始 sink 传给旧
    `PulseBackend.open_monitor` 后再标不同 target）；`pipewire` → 纯 PW；
    `auto` → Pulse 可用先 Pulse，失败一次回退纯 PW，否则直接纯 PW。
  - `AlsaBackend`：各策略沿用旧错误（无系统服务器/不可用）；`auto/pipewire`
    若 probe 显示纯 PW 可用，`select_backend` 本来会选择 `PipeWireBackend`，
    不会落到 Alsa。
  - 所有非 legacy 成功返回的 tap 统一带 `capture_mode`（`'pulse'|'pipewire'`）
    与 `target`；legacy 分支不强制覆盖（Engine legacy 不读）。

### 3. 唯一目标解析与 `.monitor` 规范化

- 唯一所有者 `resolve_monitor_target(mode, tuning, *, engine_sink=None,
  routing_default='', pw_default='')`：
  - 优先级（nonlegacy 统一）：**`capture_sink > engine_sink > 模式默认`**；
    `engine_sink` 即 Engine 的 `self._sink`；模式默认：`pulse` 用
    `routing_default`（AudioRouting/`_observe_default_snapshot`），`pipewire`
    用 `pw_default`（`audio.pw_default_sink()`）；
  - `mode == 'pulse'`：选出目标后由内部 `_strip_pulse_monitor_suffix` **循环
    去除所有尾随 `.monitor`**（幂等）：`foo`/`foo.monitor`/
    `foo.monitor.monitor` 均 → `foo`；最终 source 统一 `target + '.monitor'`，
    永不双后缀；
  - `mode == 'pipewire'`：不做后缀处理（node name 原样）；
  - `tuning=None` 安全（视作 capture_sink 为空）；非法/空 target 返回 `''`。
  - 真实 sink 名称若本身以 `.monitor` 结尾，本配置按 monitor 源后缀处理并
    去掉所有后缀；需指定该 sink 时使用其基础 sink 名称（ADR/UI 文档提示）。
  - 删除独立 `normalize_pulse_target` 公共函数（避免第二个所有者）；
    `_strip_pulse_monitor_suffix` 仅内部使用。
- `open` 与 `refresh` 都只调用 `resolve_monitor_target`，得到同一 target；
  不再分别用 `self._sink`/`pw_default_sink()`/routing default 拼接。
- 所有非 legacy 的 Pulse 采集路径（open 与 refresh）统一使用
  **`audio.pulse_sink_channels`** 作为声道查询函数，不使用
  `PipeWireBackend.sink_channels`（其保持旧返回 2，旧测试/路由不变）：
  - `open_pulse_monitor_policy(probe, sink, tuning, default_sink='',
    sink_channels_fn=None)` 默认 `fn = audio.pulse_sink_channels`（测试显式传入
    时才用传入值）；
  - Engine open 不传 `sink_channels_fn`；refresh 用
    `resolve_capture_monitor_plan(target, sink_channels_fn=
    audio.pulse_sink_channels)` 关键字调用；
  - `PulseBackend.sink_channels` 等价 `audio.pulse_sink_channels`，不受影响。
- Pulse 显式 target 计划：
  - `resolve_capture_monitor_plan(target, *, sink_channels_fn=None)`（计划新增
    于 `ds5/audio_capture.py`）：
    - 延迟导入 `audio` 避免环依赖；`target = str(target or '').strip()`；空 →
      `AudioError('无法确定默认输出 sink（系统音频监听不可用）')`；
    - 若 `target.endswith('.monitor')` → 防御性拒绝
      `AudioError('采集目标必须是 sink 名称而不是 monitor 源: ...')`
      （规范化路径不会传入）；
    - `fn = sink_channels_fn or audio.pulse_sink_channels`；
    - `plan = audio.resolve_monitor_plan(target, target, fn)`：target 同时作为
      sink 与 default，避免旧 resolver 的“sink 仅在等于 default 时才生效”
      语义覆盖目标；`audio.resolve_monitor_plan` 已把 `MonitorPlanError` 包装为
      `AudioError`，其它异常统一包装为 `AudioError`；
    - `plan.target != target` → `AudioError('采集目标解析不一致: ...')`；
    - DualSense 需 `sink_channels_fn(target) >= 4`，否则抛既有 `无法以 4 声道
      采集系统监听 ...（拒绝 2 声道下混）`；非 DualSense 返回 2ch `MonitorPlan`；
      4ch 固定 `DEFAULT_4CH_CHANNEL_MAP`。
    - target 与系统 default sink 完全无关；`default_sink` 仅作为
      `resolve_monitor_target` 在无 capture_sink/engine_sink 时的 fallback
      候选，解析成 target 后不再参与 plan。
  - `open_pulse_monitor_policy(probe, sink, tuning, default_sink='',
    sink_channels_fn=None)`：
    1. `target = resolve_monitor_target('pulse', tuning, engine_sink=sink,
       routing_default=default_sink)`；空 → 旧错误 `无法确定默认输出 sink
       （系统音频监听不可用）`；
    2. `plan = resolve_capture_monitor_plan(target, sink_channels_fn=
       sink_channels_fn or audio.pulse_sink_channels)`；
    3. `MonitorTap(source=plan.target + '.monitor', channels=plan.channels,
       backend='parec', fallback=False, channel_map=plan.channel_map)`；
       `tap.start()`；仅成功后设置 `tap.capture_mode='pulse'`、
       `tap.target=target`；失败则 `tap.close()` 后重抛原异常（不返回/不设置
       半初始化属性，不留子进程）；
    4. 断言 `plan.target == target`、`tap.source == target + '.monitor'`，即使
       `target != default_sink`。

### 4. 纯 PipeWire 监听

- `open_pure_pipewire_monitor(probe, sink, tuning)`：
  1. 目标解析：`resolve_monitor_target('pipewire', tuning, engine_sink=sink,
     pw_default=audio.pw_default_sink())`：`tuning.capture_sink`（`audio_capture_sink`
     非空）> 传入 `sink`（Engine `self._sink`）> `audio.pw_default_sink()`
     （直接 `pw-dump` 解析，不依赖 `backend.default_sink()`/pactl）；均无 →
     `AudioError('monitor_target_unresolved: 无法确定默认输出 sink')`；
  2. 目标存在性/布局：`audio.pw_sink_layout(target)` 返回 channels/
     channel_map/source；`channels is None` 或 DualSense 目标 `<4` 声道 → 抛
     既有 `无法以 4 声道采集系统监听 ...（拒绝 2 声道下混）`；非 DualSense
     2ch 保持 2ch；4ch 固定 `FL,FR,RL,RR`；
  3. 构造 `MonitorTap(source=target_node_name, channels=channels,
     backend='pwcat', fallback=False, channel_map=..., pure_pipewire=True,
     latency_ms=tuning.capture_latency_ms, ...)`；`start()`；成功后设置
     `tap.capture_mode='pipewire'`、`tap.target=target`。
- `MonitorTap` 纯 PW 模式：
  - 新增 `pure_pipewire` 属性/构造参数；不追加 `.monitor` 后缀（`source` 已是
    node name）；
  - `_spawn_pwcat()` 使用独立纯 PW 分支/属性：
    `pw-cat --record --raw --format=f32 --rate=48000 --channels=<N>
    --channel-map=<map> --latency=<latency>ms -P stream.capture.sink=true
    --target=<node> -`；
  - 默认 `capture_latency_ms=20` 时与旧 `--latency=20ms` 数值一致；旧非 pure
    分支 `_spawn_pwcat` 命令**完全不变**（无 `-P`）；
  - `capture_mode`/`target` 只在 `start()` 成功后设置；失败路径不暴露半初始化
    属性、不留下子进程。
- `audio.py` 新增纯 PW 查询（经现有 `_run_cmd` seam）：
  `pw_list_sinks`/`pw_default_sink`/`pw_sink_layout`/`pw_sink_node_id`；
  - 无 pactl 时默认 sink 从 `pw-dump` WirePlumber metadata `default.audio.sink`
    解析（真实 JSON 结构已按本机 1.6.12 固化 fixture，不猜）；解析失败 →
    `monitor_target_unresolved`，Engine `monitor=False`/写 `monitor_error`/
    保持旧 3s 重试；
  - `pw_sink_layout` 从 `pw-dump` Audio/Sink 节点 `info.props.audio.channels`
    与 `audio.position` 得到 channels/channel_map；DualSense 要求 `>=4`，未知/
    2ch 拒绝并保持既有文案；非 DualSense 维持 2ch；
  - 纯 PW 捕获只使用 `audio.pw_default_sink/pw_list_sinks/pw_sink_layout`；
    `PipeWireBackend.default_sink/list_sinks/set_default_sink/sink_channels`
    不修改（旧行为/路由/旧测试逐字不变）。
- 候选 argv 离线冻结（真实接受性 pending）：
  `pw-cat --record --raw --format=f32 --rate=48000 --channels=4
  --channel-map=FL,FR,RL,RR --latency=20ms -P stream.capture.sink=true
  --target=<sink-node-name> -`；真机 spike 记录 pw-cat 版本/真实命令，若不
  成立按结果更新 golden，不伪造。
- 本机 1.6.12 只读验证仅覆盖 2ch 命令、`pw-dump` 元数据与其他字段结构；
  4ch DualSense sink 与端到端延迟真机 pending。

### 5. Engine 接线（open 与 refresh 同源）

- `Engine._try_open_monitor`：
  - **legacy**（或旧 fake backend 缺少
    `monitor_policy_capability`/`open_monitor_policy`）：执行现有旧代码分支
    逐字不变（`backend.capability('monitor')`、`backend.open_monitor`、
    `self._routing.current_default`、`_observe_default_snapshot`、
    `resolve_monitor_plan`、`backend.sink_channels`）；legacy 忽略
    `audio_capture_sink`；旧 `_FakeAudioBackend` 测试无需改动。
  - **nonlegacy**（`tuning.capture_policy != 'legacy'` 且 backend 具备新方法）：
    - 候选 Pulse/auto-pulse 先取
      `routing_default = self._observe_default_snapshot(backend, wait=True).default_sink`
      作为 `default_sink`；pipewire 传 `default_sink=''`；
    - `tap = backend.open_monitor_policy(self._sink, policy=policy,
      tuning=tuning, default_sink=routing_default)`；
    - 成功后：`self._capture_mode = tap.capture_mode`；
      `self._monitor_target = tap.target`；`self._default_sink = tap.target`；
      `self._tap_channels = tap.channels`；auto 回退后使用 tap 实际
      `capture_mode`；不再用 `_routing.current_default` 覆盖 `_default_sink`。
- `Engine._refresh_tap_if_needed`（nonlegacy）：
  - 使用已保存的 `self._capture_mode`（auto 回退后就是实际 `'pipewire'`，不再
    按 policy auto 重猜）；
  - 计算 target（与 open 同一表达式）：
    - pulse：`routing_default = self._observe_default_snapshot(backend,
      wait=False).default_sink`；`target = resolve_monitor_target('pulse',
      tuning, engine_sink=self._sink, routing_default=routing_default)`；
    - pipewire：`target = resolve_monitor_target('pipewire', tuning,
      engine_sink=self._sink, pw_default=audio.pw_default_sink())`；
  - 声道：
    - pulse：`plan = resolve_capture_monitor_plan(target, sink_channels_fn=
      audio.pulse_sink_channels)`；`want_channels = plan.channels`；不调用
      `backend.sink_channels`；
    - pure PW：`want_channels = audio.pw_sink_layout(target).channels`
      （DualSense 要求 >=4）；
  - 比较 `target == self._monitor_target`（规范化 target，不含 `.monitor` 后缀；
    不比较 source 字符串）与 `want_channels == self._tap_channels`；只有变化才
    重开；连续 tick 不重开；
  - `self._sink` 在音频重开变化时 `_open_audio` 强制
    `_try_open_monitor` 并更新 target；
  - `capture_sink` 配置非空时 target 始终为配置节点，优先于 `self._sink` 与
    系统默认 sink；配置为空回退 `self._sink`；都无回退模式默认；legacy 不使用
    `audio_capture_sink`。
  - legacy/旧 fake：完全保留旧分支，不使用 `resolve_monitor_target`。
- 失败/回退：
  - `auto` 仅在一次 alternate 可用时启动失败回退一次；`pulse`/`pipewire` 显式
    不跨模式；`legacy` 保持旧 parec→pwcat 与错误文本；
  - sink 为空且无显式 `audio_capture_sink` 报 `monitor_target_unresolved`，不
    猜测；跨模式不直接复用 `.monitor` 字符串；
  - 失败路径保持旧 `monitor_error`/3s 重试节奏；`monitor_error` 保留。

### 6. 策略映射与 MicBridge 纯 PW 可达性

- `audio_capture_backend` 映射（最终）：

  | policy | 监听（MonitorTap） | MicBridge | 默认 sink 来源 |
  |---|---|---|---|
  | `legacy` | 旧 `backend.open_monitor`（旧 parec→pwcat）；旧 `backend='auto'` 非 Pulse 入口 | 旧 `capture_backend='auto'` / 旧构造 | 旧 `AudioRouting`/`_observe_default_snapshot` |
  | `pulse` | `open_pulse_monitor_policy`（parec）；不跨模式 | `capture_policy='pulse'`、`capture_backend='parec'` | routing default / `_observe_default_snapshot` |
  | `pipewire` | `open_pure_pipewire_monitor`；要求 `monitor_pipewire`；不跨模式 | `capture_policy='pipewire'`、`capture_backend='pwcat'` | `audio.pw_default_sink()` |
  | `auto` | Pulse 优先，失败一次回退纯 PW | 旧 `auto` 逻辑（pulse→parec，否则 pwcat） | 按当前选定模式 |

- `MicBridge`：
  - `__init__` 新增可选关键字 `capture_policy='legacy'`
    （`legacy|auto|pulse|pipewire`，缺省 legacy；旧构造/旧测试逐字不变）、
    `source_pipewire=None`（纯 PW 节点名备用源）、`capture_latency_ms=20`、
    `capture_process_time_ms=10`（缺省使旧 argv 逐字不变）；
  - `_spawn_capture(source, env)` 按 policy：
    - `legacy`：完全执行现有代码/守卫/命令顺序（Pulse 输出 backend 下
      `capture_backend='pwcat'` 仍抛旧 `AudioError`；`auto` 旧行为；旧 argv
      不变）；
    - `pulse`：仅 `parec`（source 为 Pulse 源名），不跨模式；
    - `pipewire`：仅 `pw-cat --record --raw --format=f32 --rate=48000
      --channels=1 --target=<PipeWire 节点名> -`；**绕过
      `backend_obj.name == 'pulse'` 旧 guard**（显式纯 PW 采集与输出 backend
      解耦）；要求 `pw_cat_supports_raw()`；非默认 latency 时才在 `--target`
      前加 `--latency={ms}ms`（默认 20ms 时 argv 与旧 pwcat 相同）；
    - `auto`：`backend.name == 'pulse'` 且有 Pulse 源名 → 先 parec（20/10
      默认）；失败且 `pw_cat_supports_raw()` 且 `source_pipewire` 可用 → 一次
      回退 `pwcat`（优先 `source_pipewire`）；非 Pulse 输出 backend 的 auto
      先用 `source_pipewire or source` 走 pwcat，失败再按旧规则尝试 parec；
      不无限循环。
  - `Engine._sync_mic()` 源解析：
    - `legacy`：保持旧 `source = backend.find_source(card)` +
      `MicBridge(..., backend=backend)` 完整旧构造（不传新参数/policy）；
    - `pulse`：仅 `audio.find_pulse_source_for_card(card)`（若 backend 的
      `find_source` 为 pulse 也可，但优先该 helper）；无则报旧
      `手柄麦克风源未就绪`；不把 PW 节点名传给 parec；
      `MicBridge(capture_policy='pulse', capture_backend='parec', ...)`；
    - `pipewire`：`source = audio.find_source_for_card(card)`（PW 节点名）；
      无则报旧错误；`MicBridge(source=source, capture_policy='pipewire',
      capture_backend='pwcat', ...)`；
    - `auto`：分别解析 `find_pulse_source_for_card(card)` 与
      `find_source_for_card(card)`；`MicBridge(capture_policy='auto',
      source=pulse_source or pw_source, source_pipewire=pw_source,
      capture_backend='auto', ...)`；无 Pulse 时 `source=pw_source`；失败回退
      在 MicBridge 内一次完成。
  - Engine 传 `capture_latency_ms/process_time_ms` 从 `AudioTuning`；默认
    20/10 保持旧 `parec`/`pwcat` 命令逐字一致。
  - **纯 PW 采集在 Pulse 输出 backend 下可达**：`capture_policy='pipewire'`
    绕过旧输出 backend guard，使用 PipeWire 节点名；测试覆盖。
- `audio_probe.capabilities`：旧 `monitor` 键/文案/值不变；新增
  `monitor_pipewire`（`pipewire_connected + pw_cat_raw + pw-cat +
  (pw-cli|pw-dump)`），文案标明 opt-in 与 4ch 真机 pending；`envcheck` 默认
  legacy 不显示开箱即用。
- per-app/Wine 接入仅作为 **spike**：产出研究记录与 PoC 门禁（计划路径
  `docs/spikes/p1-07-pipewire-capture.md`），不纳入 0.4.0 功能完成；不改变
  默认/不支持应用降级。

## 验收标准（分层）

### 离线验收（0.4.0 目标）

- [ ] `select_backend` 输出选择不变；`audio_capture_backend` 不改变播放命令/
  `AudioRouting`/`PipeWireBackend` 旧方法；旧 `monitor` capability 键/文案/
  值不变；新增 `monitor_pipewire` 构成正确。
- [ ] 策略矩阵：legacy 在 `PulseBackend` 精确 `parec/fallback=False`；
  `PipeWireBackend` legacy 旧方法；`legacy` 忽略 `audio_capture_sink`；`pulse`
  仅 Pulse；`pipewire` 仅纯 PW；`auto` 一次回退且不循环；`AlsaBackend` 旧错误。
- [ ] `resolve_monitor_target`：优先级 `capture_sink > engine_sink > 模式默认`；
  pulse 循环去除所有 `.monitor`（foo/foo.monitor/foo.monitor.monitor→foo）；
  pipewire 原样 node name；tuning=None 安全；target != default sink 时 open
  与 refresh 一致；连续 tick 不重开；open/refresh 使用同一函数/同一 target。
- [ ] `resolve_capture_monitor_plan`：空 target 错误；`.monitor` 防御拒绝；
  默认 `audio.pulse_sink_channels`；异常统一 `AudioError`；DualSense <4ch 抛
  既有错误、4ch 默认 fn 得 4ch plan；非 DualSense 2ch；`plan.target == target`；
  mock `audio.resolve_monitor_plan`/`pulse_sink_channels` 断言。
- [ ] 纯 PW：`pw_default_sink` 从 `pw-dump` metadata `default.audio.sink`
  `{"name": ...}` 解析；`pw_sink_layout` 读 `audio.channels`/`audio.position`；
  解析失败 `monitor_target_unresolved`/3s retry；无 pactl 路径；真实 JSON
  fixture（按本机 1.6.12 结构）；`MonitorTap` pure_pipewire 不追加 `.monitor`、
  argv 含 `--channels=N --channel-map=... --latency=...ms
  -P stream.capture.sink=true --target=<node> -`；旧非 pure argv 不变；失败
  不留子进程/不暴露半初始化属性。
- [ ] Engine：`try_open`/`refresh` 非 legacy 使用同一 target/capture_mode/
  channels；`capture_sink` 非空覆盖 `self._sink`；`self._sink` 非默认覆盖模式
  默认；config 为空回退；`PipeWireBackend.sink_channels=2` 时 policy pulse
  仍按 `audio.pulse_sink_channels` 4ch；auto 回退后 `capture_mode='pipewire'`
  不重复重开；legacy 路径逐字回归且旧 fake backend 兼容；pulse 不跨模式；
  `monitor_error` 重试。
- [ ] MicBridge：`capture_policy` 四值/`source_pipewire`/默认 argv 回归；
  legacy guard 仍报错；`pipewire` + Pulse 输出 backend + fake `Popen` 捕获纯 PW
  命令成功；auto Pulse 失败回退 pwcat 一次；`pulse` 策略只用
  `find_pulse_source_for_card`；默认 20/10 argv 逐字不变；非默认 latency 在
  `--target` 前插入。
- [ ] `SpeakerReservoir`/音箱路径、MonitorTap 旧补零/旧 argv、MicBridge 旧行为、
  旧 probe/backend/audio/mic 测试逐条不变；完整测试/baseline 通过。

### 真机验收（hardware pending，0.4.0 不勾选）

- [ ] 真实 PipeWire DualSense 4 声道 sink 监听（`--channels=4
  --channel-map=FL,FR,RL,RR`）成功采集；非 DualSense 2ch、layout 未知拒绝
  下混；无 pactl 时真实 `pw-dump` 默认 sink/布局解析。
- [ ] 真实 PipeWire/Pulse/纯 ALSA 环境表现、USB/BT 两条输出延迟、端到端采集
  延迟基线与评审目标（本 ADR 不预设数值）。
- [ ] 4ch 真实 `pw-cat` 命令接受性确认与版本记录；若命令/属性需调整，按实测
  更新 golden 与文档，不伪造。
- [ ] 按应用/流采集（PipeWire metadata/Wine）spike 结论、权限与兼容性限制
  成文；不纳入 0.4.0 功能完成。

## 迁移与回退

- 默认 `audio_capture_backend='legacy'`：`MonitorTap`/`MicBridge`/Engine/
  `audio_probe` 旧路径与旧 argv 逐字不变；新配置键（含
  `audio_capture_sink`/`audio_capture_latency_ms`/`audio_capture_process_time_ms`）
  在 `OPT_IN_DEFAULTS`/`CONFIG_SCHEMA`（ADR-0015），不进入默认 `Config.data`。
- 纯 PW 为 opt-in；`pulse`/`pipewire` 显式模式不跨模式回退；`auto` 仅在
  alternate 可用时一次回退；任何模式可通过改回 `legacy` 立即恢复旧路径。
- `PipeWireBackend.default_sink/list_sinks/set_default_sink/sink_channels` 未
  修改，无 AudioRouting/状态观察迁移成本；`audio.py` 纯 PW 查询为新增 helper。
- `MonitorTap` 旧构造参数/默认 channel map/旧 `_spawn_pwcat` 保留；`pure_pipewire`
  仅新路径使用；回退不删除新 helper。

## 风险与未验证项

- 4 声道真实 `pw-cat`/PipeWire sink 布局与端到端延迟未在本机验证（仅 2ch
  `pw-cat` 与 `pw-dump` 结构已核对）；若真实命令/属性与冻结 argv 不一致，需
  按实测更新，可能改变 golden。
- `pw-dump` JSON 结构随 WirePlumber/PipeWire 版本变化；当前按 1.6.12 fixture，
  解析失败按 `monitor_target_unresolved` 降级/重试，真机需覆盖不同版本。
- `.monitor` 循环去后缀规则对真实以 `.monitor` 结尾的 sink 名称不友好，文档
  提示使用基础 sink 名称；误配置可能采错目标。
- 纯 PW 采集在 Pulse 输出 backend 下绕过旧 guard，需确保 `source_pipewire`
  来源正确（`audio.find_source_for_card`）；旧 non-Pulse auto 逻辑与 source
  解析复杂，需矩阵测试。
- 按应用/Wine 采集未实现，仅 spike；真实环境权限/兼容性未知。

## 参考

- `ds5/audio_backend.py`（`AudioBackend`、`PulseBackend`、`PipeWireBackend`、
  `AlsaBackend`、`select_backend`）、`ds5/audio.py`（`MonitorTap`、
  `resolve_monitor_plan`、`pulse_sink_channels`、`DEFAULT_4CH_CHANNEL_MAP`、
  `_spawn_parec`、`_spawn_pwcat`、`PwOut`）、`ds5/mic.py`（`MicBridge`）、
  `ds5/engine.py`（`_try_open_monitor`、`_refresh_tap_if_needed`、`_sync_mic`、
  `_open_audio`）、`ds5/audio_probe.py`、`ds5/audio_routing.py`
- 计划新增：`ds5/audio_capture.py`（策略/`resolve_monitor_target`/
  `resolve_capture_monitor_plan`/`open_pure_pipewire_monitor`/
  `open_pulse_monitor_policy`/`AudioTuning`）
- `docs/adr/0002-latency-and-clock-contract.md`、
  `docs/adr/0007-audio-routing-ownership.md`、
  `docs/adr/0015-quality-bt-downsampler-latency-telemetry-config.md`
- `docs/roadmap-issues.md`（P1-07、P0-03）
- 本机验证记录：PipeWire 1.6.12，`pw-dump`/`pw-cat` 2ch 只读验证（4ch pending）

## 实现状态（0.3.12，P1-07 离线部分）

- **策略/目标/计划（`ds5/audio_capture.py`，新增）**：
  - `resolve_monitor_target(mode, tuning, *, engine_sink=None,
    routing_default='', pw_default='')` 为唯一目标解析：优先级
    `capture_sink > engine_sink > 模式默认`（pulse 用 routing default，
    pipewire 用 `pw_default`）；pulse 循环去除所有尾随 `.monitor`（幂等、
    唯一所有者），pipewire 节点名原样；`tuning=None` 安全，空/非法 target
    返回 `''`。
  - `resolve_capture_monitor_plan(target, *, sink_channels_fn=None)` 经
    `audio.resolve_monitor_plan(target, target, fn)` 统一 `AudioError`：
    空 target 沿用旧错误，防御性拒绝 `.monitor` 源，默认使用
    `audio.pulse_sink_channels`，要求 `plan.target == target`；DualSense
    <4 声道沿用拒绝 2 声道下混文案。
  - `open_pulse_monitor_policy` / `open_pure_pipewire_monitor`：失败时
    `close()`/清理后重抛，仅 `start()` 成功后设置 `capture_mode`/`target`；
    DualSense 双声道、未知布局拒绝下混，非 DualSense 保持 2 声道，4 声道
    固定 `FL,FR,RL,RR`；`monitor_plan_for_mode` 为 Engine open/refresh 共用
    helper（勘误：`capture_default_sink` 转调壳已删除，目标解析由
    `resolve_monitor_target` 与 `MonitorSession` 承担）。
- **纯 PipeWire 查询与 MonitorTap（`ds5/audio.py`）**：新增
  `PwSinkLayout`、`pw_list_sinks`、`pw_default_sink`、`pw_sink_layout`、
  `pw_sink_node_id`；`pw_default_sink` 解析 `pw-dump` WirePlumber metadata
  `default.audio.sink`（值 `{"name": "<node-name>"}`），`pw_sink_layout`
  读取 Audio/Sink 节点 `info.props` 的 `audio.channels`/`audio.position`。
  `MonitorTap` 新增 `pure_pipewire` 分支：不追加 `.monitor`，`_spawn_pwcat`
  追加 `-P stream.capture.sink=true` 并以节点名为 `--target`；旧非 pure
  命令与旧默认 argv 逐字不变；latency/process 校验与 telemetry 钩子保持。
- **后端分派与 probe（`ds5/audio_backend.py`、`ds5/audio_probe.py`）**：
  `monitor_policy_capability` / `open_monitor_policy` 落地；`legacy` 完全
  走旧 `open_monitor`；pulse/pipewire/auto 按策略分派，auto 仅一次跨模式
  回退；`PipeWireBackend.sink_channels` 保持旧返回 2，policy pulse 与
  refresh 统一使用 `audio.pulse_sink_channels`；`select_backend` 输出选择
  不变。`audio_probe` 旧 `monitor` 键/值/文案不变，新增
  `monitor_pipewire`（opt-in、真机 4 声道待验证文案）。
- **MicBridge 采集策略（`ds5/mic.py`）**：新增
  `capture_policy='legacy'|'auto'|'pulse'|'pipewire'` 与
  `source_pipewire`；`legacy` 旧代码/旧守卫/旧 argv 逐字不变；`pipewire`
  仅 `pw-cat` 且绕过 Pulse 输出 backend 的旧守卫；`pulse` 仅 `parec`；
  `auto` 一次回退且 pwcat 优先 `source_pipewire`；默认 20/10 argv 不变，
  默认 pwcat 无 `--latency`，仅非默认 latency 才在 `--target` 前插入。
- **Engine 接线（`ds5/engine.py`）**：非 legacy `_try_open_monitor` /
  `_refresh_tap_if_needed` 使用 policy capability/`open_monitor_policy`、
  同一 target 表达式与已保存的实际 `_capture_mode`（auto 回退后为
  pipewire），pulse plan/refresh 统一 `audio.pulse_sink_channels`，同步
  `_monitor_target`/`_default_sink`/`_tap_channels`，连续 tick 不重开；
  legacy 与旧 fake backend 完全保留旧分支。`_sync_mic` 按
  legacy/pulse/pipewire/auto 解析源并构造 `MicBridge`（legacy 旧构造不变）。
- **本机只读验证事实（PipeWire 1.6.12）**：`pw-dump` 实际 metadata
  `default.audio.sink` 值为 `{"name": "<node-name>"}`，Audio/Sink 节点
  `info.props` 含 `audio.channels`/`audio.position`（本机 2 声道为
  `[ FL, FR ]`）；2 声道命令
  `pw-cat --record --raw --format=f32 --rate=48000 --channels=2
  --channel-map=FL,FR --latency=20ms -P stream.capture.sink=true
  --target=<sink> -` 实测被接受并产出原始 f32 数据。记录见
  `docs/spikes/p1-07-pipewire-capture.md`。**4 声道 DualSense sink、真实
  端到端延迟、纯 ALSA/Pulse 真机回归与真实 `pw-dump` fixture 固化仍
  pending**；按应用/Wine 插件仅研究记录，未实现，不纳入 0.4.0 功能完成。
- **测试与默认**：新增 `tests/test_audio_capture_policy.py`、
  `tests/test_pw_select_backend_policy.py`、`tests/test_pw_monitor.py`、
  `tests/test_micbridge_pwcat_pulse_backend.py`、
  `tests/test_monitor_target_default_priority.py`、
  `tests/test_audio_capture_sink_override.py` 与
  `tests/test_wave3_engine_integration.py`（38 项）；旧默认 argv/golden/
  键集合/行为不变。全量 unittest **2009 tests OK（skipped=5；本机 venv
  复跑 skipped=13，差异为 PyGObject/可选硬件 smoke 跳过）**，
  `git diff --check` 通过。默认 `audio_capture_backend='legacy'`，关闭新
  策略即回退旧路径。
- 本 ADR 状态保持 Proposed（离线部分实现，不代表真机验收完成）；原验收
  checkbox 保持 `[ ]`。

## 实现状态（0.4.0，Wave5 最终状态）

- **离线完成（0.3.12）**：P1-07 采集策略 `legacy|auto|pulse|pipewire`、
  纯 PipeWire 监听/目标解析/`--target` 与 `-P stream.capture.sink=true`、
  Engine open/refresh 同源、MicBridge 纯 PW 可达性与 `monitor_pipewire`
  probe 已实现；默认 `audio_capture_backend='legacy'`，旧路径/旧 argv/
  `PipeWireBackend` 旧方法/AudioRouting 不变；Wave5 只读审计确认无默认
  路径/旧配置/旧 RuntimeStatus/Bridge schema 回归。
- **按应用/流采集（延期，仅研究记录）**：PipeWire 流元数据、Wine/Proton/
  插件层仅作为 spike 记录于 `docs/spikes/p1-07-pipewire-capture.md`，
  未实现、可行性/权限/兼容性 PoC 仍 pending，不纳入 0.4.0 功能完成；
  未来 libpipewire 另立 ADR。
- **真机 pending（0.4.0 不勾选）**：真实 PipeWire DualSense 4 声道 sink
  监听/非 DualSense 2ch/layout 未知拒绝、真实端到端采集延迟基线与评审
  目标、USB/BT 两条输出延迟、纯 ALSA/纯 Pulse 回归、真实 `pw-dump`
  fixture 跨版本、4ch 真实 `pw-cat` 接受性与版本记录；原验收 checkbox
  保持 `[ ]`。
- **状态**：本 ADR 保持 Proposed；0.4.0 = offline foundation + opt-in，
  不是 issue-complete。
