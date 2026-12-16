# 兼容性与已知限制

## Ubuntu 22.04 兼容基线

代码与界面以 Ubuntu 22.04 的默认组件版本为兼容基线；源码运行与构建均以这些版本为基准。

| 组件 | Ubuntu 22.04 基线版本 | 说明 |
| --- | --- | --- |
| Python | 3.10 | 源码运行与 AppDir/tar.gz 内置运行时 |
| numpy | 1.21.5 | 音频 DSP 与事件触觉合成 |
| scipy | 1.8.0 | 滤波与 DSP |
| GTK | 4.6（4.6.9） | 界面工具包 |
| libadwaita | 1.1（1.1.7） | 界面不再依赖 1.4 才有的 `Adw.SwitchRow` / `Adw.ToolbarView`：改用 `Adw.ActionRow` + `Gtk.Switch` 与 `Gtk.Box` + `Adw.HeaderBar` |
| libopus | 1.3.1 | 蓝牙桥接的扬声器/麦克风 Opus 编解码 |
| PipeWire | 0.3.48 | 其 `pw-cat` 缺少 `--raw`/`-P`，程序自动回退到 `pacat`/`parec` |

除上述版本外，界面只使用 libadwaita 1.0/1.1 与 GTK 4.6 已有的接口，较新的发行版同样可以运行。其他发行版、桌面环境与混成器组合尚未逐一实测；根据代码，预期行为如下。

## 系统要求

- Linux，`x86_64` 或 `aarch64`，且架构与运行产物一致（构建脚本不做交叉编译）。
- 内核模块：
  - `vhci-hcd`：蓝牙 → 虚拟 USB 桥接必需。Debian/Ubuntu 上若缺失，可安装 `linux-modules-extra-$(uname -r)`。
  - `hid_playstation`：DualSense HID 驱动，通常内置或可加载。
  - `snd-usb-audio`：虚拟 USB 声卡的音频驱动。
- 蓝牙：BlueZ 及桌面提供的配对界面；本应用不负责蓝牙配对。
- 设备权限：桌面用户需要读写 DualSense 的 `/dev/hidraw*` 与 `/dev/input/event*`，并需要可写 `vhci-hcd` 的 `attach`/`detach`。`tools/setup_root.sh` 会安装 udev 规则（`054c:0ce6` 与 `054c:0df2`，USB 与蓝牙均匹配 hidraw 与 input 节点，`MODE="0660", TAG+="uaccess"`）并把 vhci 属性归属桌面用户（`chown` + `chmod 600`，不是 666）。
- 音频外部命令与库：完整功能需要 PipeWire + `pipewire-pulse` + 会话管理器（WirePlumber，或 Ubuntu 22.04 的 `pipewire-media-session`），以及 `pactl`、`parec`、`pacat`、`pw-cli`、`pw-dump`（`pw-cat` 支持时优先使用）。直接 ALSA 播放路径通过 `ctypes` 加载 `libasound.so.2`；蓝牙桥接 Opus 需要 `libopus.so.0`；RNNoise 需要可选的 `librnnoise.so.0`。
- 源码运行依赖的发行版包名见 [install-from-source.md](install-from-source.md)。

## 音频栈与降级矩阵

项目不提供纯 PulseAudio 后端；完整音频功能（系统音频 → 握把触觉、PipeWire 虚拟降噪麦克风）以 PipeWire + `pipewire-pulse` 为基准。

### 外部命令与库的用途

| 命令/库 | 用途 | 缺失或限制时 |
| --- | --- | --- |
| `pactl` | 查询默认 sink/source、列出 sink/source/sink-input、调节/移动流 | 无法解析默认监听源与虚拟 sink 确认，音频管线会失败 |
| `parec` | 捕获监听源与麦克风（PulseAudio 兼容接口） | 仅当 `pw-cat` 支持 `--raw`/`--properties` 时可回退到 `pw-cat`；PipeWire 0.3.48 下则不可用 |
| `pacat` | 播放到 PipeWire/PulseAudio sink（`pw-cat` 回退路径） | 旧版 `pw-cat` 无法播放触觉/麦克风虚拟 sink |
| `pw-cli` | 创建/销毁运行时 null sink（虚拟降噪麦克风 `ds5-mic-dn`） | 虚拟降噪麦克风不可用 |
| `pw-dump` | 节点发现、按 ALSA 卡匹配 sink/source；`pw-cli` 查询失败时的回退 | 无法映射到 PipeWire sink（可能退回直接 ALSA 输出） |
| `pw-cat` | 支持 `--raw`/`-P` 时用于捕获/播放 | 程序探测 `pw-cat --help`，不支持时自动跳过并回退 `parec`/`pacat` |
| `libasound.so.2` | 直接 ALSA `hw:<card>,0` 4 声道输出 | 直接 ALSA 路径不可用 |
| `libopus.so.0` | 蓝牙桥接的扬声器/麦克风 Opus 编解码 | 桥接后端无法启动，`connection=auto` 回退到裸蓝牙基础功能 |
| `librnnoise.so.0` | 可选的 RNNoise 神经网络降噪 | 自动禁用 RNNoise，其余降噪仍可用 |

### PipeWire 0.3.48 与 ALSA 卡匹配

- PipeWire 0.3.48 的 `pw-cat` 不支持 `--raw` 与 `-P/--properties`。程序通过探测 `pw-cat --help` 的输出决定是否使用 `pw-cat`；不支持时，`PwOut`、`MonitorTap`、`MicBridge` 会自动回退到 `pacat`/`parec`（走 `pipewire-pulse` 兼容接口）。因此 Ubuntu 22.04 上需要安装 `pulseaudio-utils`。
- PipeWire 节点与 ALSA 卡的匹配支持多种属性：`api.alsa.path`（`hw:`、`plughw:`、`front:`、`sysdefault:`、`default:`、`dmix:`、`dsnoop:`、`plug:`，以及 `CARD=...`、`hw:CARD=...,DEV=...` 等形式）和 `api.alsa.card`、`api.alsa.pcm.card`、`api.alsa.card.id`、`api.alsa.pcm.card.id`、`api.alsa.card.name`、`api.alsa.pcm.card.name`、`api.alsa.card.longname`、`api.alsa.pcm.card.longname` 等属性，用于把音频卡映射到正确的 sink/source 节点。
- 打包产物（AppImage/tar.gz）启动外部命令时会清除 `LD_LIBRARY_PATH`、`LD_PRELOAD`、`LD_AUDIT`、`GCONV_PATH`、`LOCPATH`、`PYTHONPATH`、`PYTHONHOME`、`GI_TYPELIB_PATH`、`GSETTINGS_SCHEMA_DIR`、`GDK_PIXBUF_MODULE_FILE`、`PYTHONSAFEPATH`、`DS5_LIB_DIR`，避免捆绑库干扰宿主的 PipeWire/PulseAudio 工具；`XDG_RUNTIME_DIR`、`DBUS_SESSION_BUS_ADDRESS`、`PULSE_SERVER`、`DISPLAY` 等会话变量保持不变。

### 降级矩阵

| 环境 | 系统音频 → 握把触觉 | PipeWire 虚拟降噪麦克风（`ds5-mic-dn`） | HID/电量/扬声器硬件控制 | 蓝牙桥接（含虚拟声卡/麦克风） |
| --- | --- | --- | --- | --- |
| PipeWire + `pipewire-pulse` + 会话管理器 + `pulseaudio-utils` | 支持 | 支持（需要 `pw-cli`） | 支持 | 支持（需要 `vhci-hcd` 与 `libopus`） |
| PipeWire 0.3.48（上述组合） | 支持（`pacat`/`parec` 回退） | 支持（需要 `pw-cli`） | 支持 | 支持（需要 `vhci-hcd` 与 `libopus`） |
| 纯 PulseAudio（无 PipeWire） | 不可用/不受支持 | 不可用 | 支持 | 支持（桥接自带虚拟 USB 声卡与麦克风，需要 `libopus`） |
| 仅 ALSA（无 `pactl`/PipeWire） | 不可用（音频管线失败） | 不可用 | 支持 | 支持（需要内核 `snd-usb-audio`、`libopus`） |

说明：

- 仅 ALSA 或缺少 `pactl` 时，引擎无法解析监听源，音频管线会失败（状态显示音频/触觉不可用），但手柄输入、电量与扬声器硬件控制不依赖该管线。
- 在蓝牙桥接模式下，虚拟 USB 麦克风的降噪/RNNoise/噪声门链路由桥接后端直接处理，不依赖 PipeWire 虚拟 sink；虚拟 USB 声卡由内核 `snd-usb-audio` 提供。
- 缺少 `pw-cat`、`libasound`、`librnnoise` 时，对应功能会自动降级或禁用，应用仍可运行。

## 显示服务器与系统托盘

- 界面基于 GTK4 + libadwaita，不依赖 KDE 或 Wayland 专用 API；X11 与 Wayland 均可运行。
- 托盘通过会话 D-Bus 上的 `StatusNotifierItem`（`org.kde.StatusNotifierItem`）与 `com.canonical.dbusmenu` 实现，无需 AppIndicator 或 GTK3 绑定。
- 托盘依赖桌面提供 `StatusNotifierWatcher`（`org.kde.StatusNotifierWatcher` 或 `org.freedesktop.StatusNotifierWatcher`）且注册了 host：
  - KDE Plasma 等自带支持；
  - GNOME 默认没有，需要安装 AppIndicator 扩展；
  - XFCE、Cinnamon、MATE、LXQt、Budgie 等需要各自面板的托盘插件；
  - i3/sway 等需要 waybar、polybar 等宿主。
- 没有可用的 watcher/host 时，托盘保持休眠状态（`available=False`），配置项“关闭时最小化到托盘”（`minimize_to_tray`，默认关闭）不会隐藏窗口，关闭窗口会正常退出。

## 内核模块、内核版本与 DualSense Edge

- 蓝牙桥接使用 `vhci-hcd` 的 `/sys/devices/platform/vhci_hcd.*/{attach,detach,status}`，读取 raw 蓝牙 `0x31` 报告并通过 USB/IP 提供虚拟 USB 复合设备；内核再绑定 `hid_playstation` 与 `snd-usb-audio`。缺少 `vhci-hcd` 时桥接失败，`connection=auto` 会回退到裸蓝牙手柄的基础功能（无虚拟声卡/触觉/虚拟麦克风）。
- `tools/setup_root.sh` 会加载 `vhci-hcd`（失败则中止并提示 Debian/Ubuntu 的 `linux-modules-extra`）与 `hid_playstation`（失败只警告），并写入 `/etc/modules-load.d/dualsense-linux.conf`。
- 无 systemd 的发行版不会安装开机 oneshot 服务，脚本会给出警告；udev 规则仍会安装（若存在 `udevadm` 会重载规则并触发事件），vhci 权限在脚本运行时立即应用。无 `udevadm` 时不会立即重载/触发 udev 规则。
- DualSense Edge（PID `0x0df2`）支持范围：
  - 设备枚举（`ds5/device.py` 按 `054c:0ce6`/`054c:0df2` 识别）、音频卡识别（`ds5/audio.py`）、界面模型显示为 "DualSense Edge"。
  - 输入报告额外按键解析为 `fn1`、`fn2`、`paddle_left`、`paddle_right`；USB 报告位于 `raw[10]` 的 bit 4–7，蓝牙报告位于 `raw[11]` 的 bit 4–7（对应公共块第 10 字节）。这是应用直接解析 raw hidraw 报告实现的，不依赖内核 evdev 的按键映射。
  - 蓝牙桥接仍虚拟为标准 DualSense（`054c:0ce6`，见 `ds5/usbip/descriptors.py`），不伪装 Edge 描述符，也不提供 Edge Profile 或扳机死区配置。
  - 内核侧：Ubuntu 22.04 的 `5.15.0-60.66+` 已回移 Edge 初始支持；通过内核 evdev 使用额外按键需要 Linux 7.2+（或 DKMS 补丁）。由于本应用读取 raw hidraw 报告，额外按键解析不受该内核版本限制。

## 打包产物与沙箱限制

- AppImage 与 tar.gz 只打包用户态应用及部分运行库（GTK/libadwaita/Python/numpy/scipy，以及构建机存在时的 `librnnoise`/`libopus`），不包含内核模块、udev 规则或 root 初始化；首次使用仍需完成 root 初始化（tar.gz 的 `install.sh` 会自动调用 `setup_root.sh`，AppImage 需手动运行）。
- AppImage 运行依赖宿主 glibc 不低于构建机，以及宿主的图形/GPU 驱动库；需要在旧的 glibc 基线（例如 Ubuntu 22.04 容器/虚拟机）中构建才能兼容 22.04，详见 [building.md](building.md)。
- AppImage 挂载运行需要 FUSE2：Ubuntu 22.04 默认没有 `libfuse2`，可安装该包或使用 `--appimage-extract-and-run`；Ubuntu 24.04 对应 `libfuse2t64`。tar.gz 不依赖 FUSE，可用 `install.sh` 安装。
- Flatpak 沙箱无法写 sysfs、加载内核模块、安装 udev 规则或抓取 evdev，不适合本应用（尤其蓝牙桥接）。WSL2、Android 容器和纯容器环境未验证，预计严重降级或不可用。
