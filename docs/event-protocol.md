# 本地事件触觉协议

本应用在运行时启动一个仅绑定本机回环地址（`127.0.0.1`）的 TCP 事件服务，供本机其他程序（游戏、脚本、集成层）通过 JSON Lines 发送瞬态触觉事件与持续层，把合成结果叠加到握把触觉输出。

实现文件：

- `ds5/event_proto.py`：消息格式、校验、事件/变体注册表与常量；
- `ds5/event_server.py`：loopback TCP 服务、会话、限流与错误处理；
- `ds5/event_synth.py`：瞬态事件与持续层的 DSP 合成；
- `ds5/haptic_mixer.py`：从队列取命令、合成并与系统音频触觉混合（含 ducking）。

协议只影响握把的合成触觉输出，不改变手柄原生振动或原生音频触觉；关闭“音频与事件触觉（握把）”开关（`haptics_enabled=false`）时不会输出事件触觉，并会丢弃排队/活动状态。没有连接手柄或音频管线不可用/重建时，引擎会丢弃尚未处理的排队事件与当前事件状态，不会跨设备保留。

## 传输与基本格式

- 协议版本：`1`。
- 传输：TCP，仅 `127.0.0.1`（即使构造时传入其他 host 也会强制回环）。
- 端口：默认 `27832`；可用环境变量 `DUALSENSE_EVENT_PORT` 覆盖（取值 `0`–`65535`；非法或越界回退到默认端口；`0` 表示由系统分配临时端口）。若使用 `0` 或非默认端口，实际端口会反映在引擎状态 `event_port` 中，界面“总览 → 音频链路”会显示“事件端口: <port>”。
- 每条消息是一行 UTF-8 JSON 对象，以 `\n` 结尾；单行最大 **4096 字节**（不含换行符）。超出限制、非法 UTF-8、非法 JSON、非对象顶层值、`NaN`/`Infinity` 等非有限常量都会触发致命错误并关闭连接。
- 空行/纯空白行会被忽略。发送方可以忽略字段顺序；服务端会忽略命令中未定义的额外字段。
- 服务端发出的消息同样为紧凑 JSON 行（`\n` 结尾）。`event`、`layer`、`control` 成功时**没有确认回复**；`ping` 返回 `pong`；错误返回 `error`；握手成功返回 `welcome`。

## 握手与会话

连接建立后的第一条非空行必须在 **2.0 秒**内发送 `hello`：

```json
{"type":"hello","v":1,"client":"my-game/1.0"}
```

- `v` 必须为整数 `1`（布尔值不算）；
- `client` 为客户端标识，需匹配正则 `[A-Za-z0-9][A-Za-z0-9._/-]{0,63}`（1–64 字符，首字符为字母或数字）。

握手成功返回：

```json
{"type":"welcome","v":1,"sid":1,"lease_ms":1000,"limits":{"max_clients":8,"max_line":4096}}
```

- `sid`：会话编号，从 `1` 开始递增，用于区分并发客户端。
- `lease_ms`：持续层租约（默认 1000 ms），客户端需在租约内刷新层，见下文。
- `limits`：`max_clients=8`、`max_line=4096`。
- 同时最多 **8** 个连接（达到上限后新连接会收到 `rate_limited` 错误并被关闭）。
- 完成握手后，客户端需保持活动：**3.0 秒**内没有有效命令或 `ping` 会被视为心跳超时并断开。
- 握手失败：服务端发送 `error` 后关闭连接；超时未发送 `hello` 则直接关闭。
- 会话断开（或服务停止关闭连接）时，服务端会为该已握手会话排入 `SessionClosed`，清除该会话仍在播放的瞬态声音与持续层；未完成握手的连接断开不会产生 `SessionClosed`。

## 错误与限流

错误消息格式：

```json
{"type":"error","code":"bad_request","msg":"unsupported control op"}
```

| `code` | 含义 | 是否关闭连接 |
| --- | --- | --- |
| `bad_json` | 非法 UTF-8/JSON、非对象顶层值、非有限数值等 | 是（致命） |
| `too_large` | 单行超过 4096 字节 | 是（致命） |
| `bad_version` | `hello.v` 不是 1 | 是（致命） |
| `bad_request` | 缺少/错误字段、非法数值、未知命令类型、未知 control op 等 | 否（累计违规计数） |
| `unsupported_name` | 未知事件、事件不支持该变体、未知层事件/变体 | 否（累计违规计数） |
| `rate_limited` | 超过事件/层、控制、ping 或错误回复的限流，或连接数达到上限 | 否（累计违规计数；连接数上限直接关闭） |

- 默认限流（`ds5/event_proto.py` 常量 / `EventServer` 默认参数）：

| 类别 | 单客户端限制 | 全局限流 |
| --- | --- | --- |
| `event` 与 `layer` | 100 次/秒，突发 32（令牌桶） | 300 次/秒，突发 24（所有客户端共享，与单客户端桶同时扣减） |
| `control` | 使用单客户端事件桶（100 次/秒，突发 32） | 不占用全局事件桶 |
| `ping` | 5 次/秒，突发 5 | 无 |
| 错误回复 | 2 次/秒（容量 2），超出后错误回复会被抑制（可能收不到对应 error） | 无 |

- 非法命令与触发限流的命令都会增加违规计数；默认累计 **24** 次后服务端关闭连接。`bad_json`/`too_large`/`bad_version` 会立即关闭。
- 服务端内部待处理队列容量为 **512**（`EventInbox`）；队列满时丢弃最旧的一条命令并计入 `queue_drops`，新命令仍入队。
- 服务端状态（内部 `EventServer.status()`）包含 `running`、`port`、`clients`、`received`、`drops`、`queue_drops`、`rate_limited`、`errors`、`error`；引擎状态中对应的对外字段为 `event_port` 与 `event_error`。

## 命令参考

### `event`：瞬态触觉事件

```json
{"type":"event","event":"weapon.fire","variant":"rifle","intensity":0.8,"pan":-0.3,"seq":42}
```

| 字段 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- |
| `type` | 是 | — | 固定为 `"event"` |
| `event` | 是 | — | 必须属于下方瞬态事件表 |
| `variant` | 否 | `"default"` | 必须属于该事件的变体列表 |
| `intensity` | 否 | `0.6` | 有限数字，范围 `[0, 1]`，越界自动截断 |
| `pan` | 否 | `0.0` | 有限数字，范围 `[-1, 1]`，`-1` 全左、`+1` 全右，越界自动截断 |
| `seq` | 否 | 无 | 整数 `0`–`2^53-1`；仅校验并随命令传递，当前不用于去重或排序 |

瞬态事件与变体（`TRANSIENT_VARIANTS`）：

| 事件 | 可用变体 |
| --- | --- |
| `weapon.fire` | `pistol`、`rifle`、`smg`、`shotgun`、`sniper`、`bow`、`default` |
| `combat.parry` | `perfect`、`normal`、`default` |
| `combat.block` | `default` |
| `combat.clash` | `steel`、`wood`、`stone`、`default` |
| `combat.hit` | `light`、`heavy`、`flesh`、`default` |
| `motion.footstep` | `grass`、`stone`、`wood`、`metal`、`gravel`、`sand`、`snow`、`water`、`mud`、`leaves`、`ice`、`default` |
| `motion.swing` | `blade`、`default` |
| `motion.land` | `light`、`heavy`、`default` |
| `motion.bow_release` | `arrow`、`default` |
| `ui.tick` | `move`、`confirm`、`cancel`、`error`、`default` |
| `impact` | `blunt`、`explosion`、`default` |

### `layer`：持续触觉层

开启或刷新一层持续触觉：

```json
{"type":"layer","id":"rain","on":true,"event":"ambience.weather","variant":"rain","intensity":0.5,"pan":0.2}
```

释放一层：

```json
{"type":"layer","id":"rain","on":false}
```

| 字段 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- |
| `type` | 是 | — | 固定为 `"layer"` |
| `id` | 是 | — | 层标识，匹配 `[A-Za-z0-9._-]{1,32}`；同一会话内同 `id` 表示同一层 |
| `on` | 否 | `true` | 必须为布尔值 |
| `event` | `on=true` 时必填 | — | 必须属于下方持续层事件表 |
| `variant` | 否 | `"default"` | 必须属于该层事件的变体列表 |
| `intensity` | 否 | `0.4` | 有限数字，`[0, 1]`，越界截断 |
| `pan` | 否 | `0.0` | 有限数字，`[-1, 1]`，越界截断 |

持续层事件与变体（`LAYER_VARIANTS`）：

| 事件 | 可用变体 |
| --- | --- |
| `ambience.weather` | `wind`、`rain`、`default` |
| `motion.bow_draw` | `taut`、`default` |

行为细节：

- **租约**：每收到一次 `on=true`（同一 `id` 也按更新处理），该层的过期时间刷新为 `当前合成位置 + lease_ms`（默认 1000 ms）。若超过租约未刷新，层自动释放并淡出。客户端应在 `lease_ms` 内周期性重发 `on=true`（通常用相同参数）以维持层。
- **更新**：相同 `id` 的 `on=true` 在原层上更新强度/声像/变体并刷新租约；若变体/音色变化会重新初始化滤波状态，否则保持滤波状态平滑更新。
- **释放**：`on=false` 时若该层存在，则淡出释放（约 150 ms 淡出）；若不存在则为无操作。`on=false` 时可选携带 `event`/`variant`（若提供会校验合法性），`intensity`/`pan` 若提供会校验/截断但不会改变释放行为。
- **容量**：同一会话最多 4 个活动层（`on=true`），所有会话合计最多 8 个活动层；超出的新层会被丢弃（计入合成器 `dropped`），更新已有 `id` 不受影响。
- 释放/过期后的层完成淡出后从状态中移除；`control clear` 或会话关闭会立即删除该会话的层。

### `control`：清空当前会话

```json
{"type":"control","op":"clear"}
```

- 仅支持 `op="clear"`；其他值返回 `bad_request`。
- 立即清除**当前会话**的所有瞬态声音与持续层（不淡出，不影响其他会话）。

### `ping`

```json
{"type":"ping"}
```

返回：

```json
{"type":"pong"}
```

用于保活/心跳（刷新 3 秒活动计时）。`ping` 也受 5 次/秒、突发 5 的限流。

## 合成与混音语义

- **采样与声道**：内部合成固定为 48 kHz 立体声（float32）；每帧音频块 480 样本（10 ms），最终只把握把触觉写入 4 声道输出的第 3/4 声道（索引 2/3），不驱动手柄扬声器声道。
- **瞬态事件**：预渲染为阻尼模态正弦 + 带限噪声的短促波形，时长约 0.10–0.60 s（随事件/变体变化），含 1–3 ms 起音与事件特定衰减；最终低通约 340 Hz、零均值，左右声道独立；总活跃瞬态声音上限 **24**，达到上限时丢弃新事件（计入 `dropped`）。强度增益曲线为 `intensity^1.3`；声像采用平衡律（`pan=-1` 右声道为 0、`pan=+1` 左声道为 0、居中时左右均为 1.0）。每个声音使用确定性种子。
- **持续层**：带限立体声噪声纹理加慢速调制（如风声起伏/雨声颗粒/拉弓张力），起音淡入约 30 ms、释放淡出约 150 ms；强度与声像变化约 30 ms 平滑；总输出同样低通约 340 Hz。
- **混音器（`HapticMixer`）**：
  - 每个 480 样本块最多从队列取出 32 条命令；`layer`/`control`/会话关闭立即应用，`event` 每块最多应用 **2** 条，超出的瞬态事件在该块内丢弃（计入 `dropped_events`）。
  - 有活动持续层时，系统音频触觉底噪被压低到约 **0.18**；有瞬态声音或其结束后的保持窗口（约 **120 ms**）时，底噪被压低到约 **0.35**；duck 的起音时间常数约 15 ms、释放约 280 ms。
  - 混合结果用 `tanh` 软限幅，上限约 **0.95**；没有事件/层且 duck 已回到 1.0 时，原样返回系统音频触觉信号（不改变原有路径）。
  - 关闭 `haptics_enabled` 时返回静音并清空队列/合成状态；事件服务仍可接受连接，但命令不会产生握把输出。

## 客户端示例（Python 标准库）

```python
import json
import os
import socket
import time

port = int(os.environ.get("DUALSENSE_EVENT_PORT", "27832"))
sock = socket.create_connection(("127.0.0.1", port), timeout=3.0)
reader = sock.makefile("rb")


def send(obj):
    data = json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    sock.sendall(data + b"\n")


def recv():
    line = reader.readline()
    if not line:
        raise ConnectionError("event server closed the connection")
    return json.loads(line)


send({"type": "hello", "v": 1, "client": "demo/1.0"})
welcome = recv()
if welcome.get("type") != "welcome":
    raise SystemExit(f"handshake failed: {welcome}")

lease_s = welcome["lease_ms"] / 1000.0
print("session", welcome["sid"], "lease_ms", welcome["lease_ms"])

try:
    # 瞬态事件（无成功回复）
    send({"type": "event", "event": "weapon.fire", "variant": "rifle",
          "intensity": 0.8, "pan": -0.2, "seq": 1})

    # 持续层：每 lease_ms 内刷新一次
    layer = {"type": "layer", "id": "rain", "on": True,
             "event": "ambience.weather", "variant": "rain",
             "intensity": 0.5, "pan": 0.0}
    send(layer)
    for _ in range(3):
        time.sleep(lease_s * 0.8)
        send(layer)

    # 心跳并等待 pong（期间若产生 error 会被打印；错误回复可能被限流抑制）
    send({"type": "ping"})
    deadline = time.monotonic() + lease_s * 2
    while time.monotonic() < deadline:
        msg = recv()
        if msg.get("type") == "error":
            print("server error:", msg)
        elif msg.get("type") == "pong":
            break

    # 释放层并清空本会话
    send({"type": "layer", "id": "rain", "on": False})
    send({"type": "control", "op": "clear"})
finally:
    sock.close()
```

一次典型消息序列：

```text
-> {"type":"hello","v":1,"client":"demo/1.0"}
<- {"type":"welcome","v":1,"sid":1,"lease_ms":1000,"limits":{"max_clients":8,"max_line":4096}}
-> {"type":"event","event":"impact","variant":"explosion","intensity":0.9,"pan":0.3}
-> {"type":"layer","id":"wind","on":true,"event":"ambience.weather","variant":"wind","intensity":0.4}
-> {"type":"ping"}
<- {"type":"pong"}
-> {"type":"layer","id":"wind","on":false}
```

注意事项：

- 客户端应至少每 `lease_ms` 刷新一次活动层，并至少每 3 秒发送心跳/有效命令；否则层会过期或连接会被关闭。
- 出错时先读取 `error` 的 `code`/`msg`；遇到致命错误（`bad_json`/`too_large`/`bad_version`）服务端会关闭连接，需要重新连接并完成握手。
- 服务只接受回环连接，任何本机进程都可访问；它仅能影响握把的合成触觉，不会修改原生振动或扬声器/麦克风配置。
