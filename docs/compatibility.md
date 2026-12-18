# 兼容性与已知限制

## Ubuntu 22.04 兼容基线

代码与界面以 Ubuntu 22.04 的默认组件版本为兼容基线；源码运行、AppImage/tar.gz 构建与发布均以这些版本为基准。发布产物应在 Ubuntu 22.04（glibc 2.35、Python 3.10）上构建并强制 glibc 基线检查（GitHub CI/Release 与 `tools/build_release.sh` 如此）。

| 组件 | Ubuntu 22.04 基线版本 | 说明 |
| --- | --- | --- |
| Python | 3.10 | 源码运行与 AppDir/tar.gz 内置运行时 |
| numpy | 1.21.5 | 音频 DSP 与事件触觉合成 |
| scipy | 1.8.0 | 滤波与 DSP |
| GTK | 4.6（4.6.9） | 界面工具包 |
| libadwaita | 1.1（1.1.7） | 界面不再依赖 1.4 才有的 `Adw.SwitchRow` / `Adw.ToolbarView`：改用 `Adw.ActionRow` + `Gtk.Switch` 与 `Gtk.Box` + `Adw.HeaderBar` |
| libopus | 1.3.1 | 蓝牙桥接的扬声器/麦克风 Opus 编解码 |
| PipeWire | 0.3.48 | 其 `pw-cat` 缺少 `--raw`/`-P`，仅影响纯 PipeWire 原生降级路径；Pulse 协议主路径使用 `pacat`/`parec` |

AppImage/tar.gz 在 Ubuntu 22.04 基线上构建时内置 Python 3.10、PyGObject、GTK 4.6、libadwaita 1.1、numpy 1.21.5、scipy 1.8.0、libopus 1.3.1 等；源码运行使用宿主提供的版本。

除上述版本外，界面只使用 libadwaita 1.0/1.1 与 GTK 4.6 已有的接口，较新的发行版同样可以运行。其他发行版、桌面环境与混成器组合尚未逐一实测；根据代码，预期行为如下。

## 系统要求

- Linux，`x86_64` 或 `aarch64`，且架构与运行产物一致（构建脚本不做交叉编译）。

### AppImage / tar.gz 已捆绑

- Python 运行时、PyGObject、GTK4、libadwaita、GdkPixbuf（含典型 GdkPixbuf loaders）、numpy、scipy。
- `libasound.so.2`、`libopus.so.0`（构建必需项，缺失会导致构建失败并给出包名提示）；构建机可用时还捆绑 `librnnoise`（缺失仅警告）。
- PipeWire 客户端模块、SPA 插件与配置（`usr/lib/pipewire-0.3`、`usr/lib/spa-0.2`、`usr/share/pipewire`）在构建机存在时打包，仅用于纯 PipeWire 原生降级路径；缺少时仅警告，不阻断构建。
- Pulse 协议主路径客户端工具 `pactl`/`parec`/`pacat` 与共享库闭包（构建必需，缺失会失败）；构建机可用时还捆绑 `pw-cli`/`pw-dump`/`pw-cat`（可选原生路径）。`usr/bin/` 下的自定位 wrapper 会在执行时重新设置 AppDir 的 `LD_LIBRARY_PATH`，并在对应目录存在时导出 `PIPEWIRE_MODULE_DIR`、`SPA_PLUGIN_DIR`、`PIPEWIRE_CONFIG_DIR`。
- 文档与许可：`usr/share/doc/dualsense-linux/` 下的 `VERSION`、`LICENSE`、`README.md`、`THIRD_PARTY_NOTICES.md`、`LICENSES/PS5Haptics-MIT.txt` 等；AppDir 根目录另有 `LICENSE`。
- tar.gz 与 AppImage 共用同一 AppDir 布局；tar.gz 额外带有安装脚本 `install.sh`。

### 仍依赖宿主提供

- 内核模块：`vhci-hcd`（蓝牙 → 虚拟 USB 桥接必需；Debian/Ubuntu 缺失时安装 `linux-modules-extra-$(uname -r)`）、`hid_playstation`（DualSense HID 驱动，通常内置或可加载）、`hid_generic`（蓝牙桥接切换物理手柄所需的通用 HID 驱动，通常内置或可加载）、`snd-usb-audio`（虚拟 USB 声卡音频驱动）。
- 系统服务与权限：udev、logind/systemd 会话，以及首次 root 初始化（`setup_root.sh` 写入 udev 规则、权限 helper 与可选的 systemd oneshot 服务；无 systemd 时仅警告并退化，见下文）；BlueZ 及桌面配对界面（本应用不负责蓝牙配对）。
- 音频服务：音频后端自动探测，不绑定特定音频服务器。优先使用本地 Pulse 协议服务（PulseAudio 或 `pipewire-pulse`，由 `pactl`/`parec`/`pacat` 访问，覆盖 Ubuntu 22.04 的两种桌面音频栈与现代 PipeWire 桌面）；纯 PipeWire 无 `pipewire-pulse` 时降级到原生 `pw-cli`/`pw-dump`/`pw-cat`；纯 ALSA 或没有音频服务器时仅保留直接 ALSA 输出、事件触觉、HID 与蓝牙桥接，系统监听与虚拟麦克风明确标注不可用。详见下方矩阵。
- 显示与图形：X11 或 Wayland 显示服务器、GPU/图形驱动库（不打包 `libGL*`、`libEGL*`、`libGLX*`、`libGLES*`、`libOpenGL*`、`libdrm*`、`libgbm*`、`libvulkan*`、`libnvidia*`、`libcuda*` 等）；系统托盘依赖桌面提供 `StatusNotifierWatcher`（GNOME 需 AppIndicator 扩展等）。
- glibc：不打包 glibc 核心库（`ld-linux*`、`libc`、`libm` 等）；内置二进制要求宿主 glibc 不低于构建机，发布基线为 Ubuntu 22.04 / glibc 2.35。
- 设备权限：桌面用户需要读写 DualSense 的 `/dev/hidraw*` 与 `/dev/input/event*`，并需要可写 `vhci-hcd` 的 `attach`/`detach`。`setup_root.sh` 会安装 udev 规则：USB/虚拟 USB（`0003:`）的 hidraw/input 节点使用 `MODE="0660", TAG+="uaccess"`；蓝牙（`0005:`）节点仅归属目标桌面用户（`OWNER` + `MODE="0600"`，不带 `uaccess`）以便桥接临时隐藏/恢复；`input/event*` 均设置 `LIBINPUT_IGNORE_DEVICE=1`。vhci 属性归属桌面用户（`chown` + `chmod 600`，不是 666）；全局 HID `bind`/`unbind` 与 `ignore_special_drivers` 保持 root-only，驱动切换仅通过安装的严格 root helper 与对应 sudoers 规则完成。

`--check`（AppImage）或 `tools/install-source.sh --check`（源码）会输出逐项环境报告，覆盖系统/架构、Python 与用户态模块、运行库、外部命令、内核模块/权限与会话项；对缺失的必需项（以及可安装的软件包、内核模块、udev 权限等）按当前发行版（Debian/Ubuntu、Fedora、Arch、SUSE 家族）给出精确安装命令或 setup 提示。检查不会自动安装任何软件。AppImage 模式下已捆绑的模块、库与命令会标记为“已捆绑”。源码运行依赖的发行版包名见 [install-from-source.md](install-from-source.md)。

## 音频栈与降级矩阵

项目不硬绑定特定音频服务器：主路径是 Pulse 兼容协议（`pactl`/`parec`/`pacat`），同一套实现覆盖 PulseAudio 与 `pipewire-pulse`；纯 PipeWire 无 `pipewire-pulse` 时降级到原生 `pw-cli`/`pw-dump`/`pw-cat`；纯 ALSA 或缺少音频服务时保留直接 ALSA 输出（事件触觉与蓝牙桥接可用），系统音频监听与虚拟降噪麦克风按能力标注不可用并显示原因。

AppImage/tar.gz 已捆绑 `libasound`、`libopus`、Pulse 主路径工具 `pactl`/`parec`/`pacat` 与库；构建机可用时还捆绑 `pw-cli`/`pw-dump`/`pw-cat` 及 PipeWire 客户端模块/SPA 插件/配置（wrapper 自定位加载 AppDir 库并条件导出 PipeWire 目录变量）。源码运行则需要宿主提供对应工具与库；`envcheck` 会实际探测连接并报告当前选用的音频后端能力与实际原因。

### 外部命令与库的用途

| 命令/库 | 用途 | 缺失或限制时 |
| --- | --- | --- |
| `pactl` | Pulse 协议控制面：默认 sink/source、列出端点、`load-module module-null-sink`、音量/流重定位 | 无法使用 Pulse 主路径；自动降级到 PipeWire 原生或 ALSA，能力状态报告原因 |
| `parec` | Pulse 协议采集监听源与手柄麦克风 | 系统监听与 Pulse 虚拟麦克风不可用（纯 PipeWire 原生路径可用时除外） |
| `pacat` | Pulse 协议播放触觉输出与虚拟麦克风降噪流 | 无法使用 Pulse 输出/虚拟麦克风；回退直接 ALSA 输出（听不到系统音频混流） |
| `pw-cli` | 纯 PipeWire 原生路径创建/销毁 null sink（Pulse 路径改用 `pactl module-null-sink`） | 原生虚拟麦克风不可用；Pulse 路径不受影响 |
| `pw-dump` | 纯 PipeWire 原生路径节点发现与 ALSA 卡匹配（Pulse 路径用 `pactl -f json` 匹配） | 原生端点映射不可用；Pulse 路径不受影响 |
| `pw-cat` | 纯 PipeWire 原生路径采集/播放（需 `--raw`/`-P`） | 不支持时原生路径降级为 ALSA 输出；Pulse 路径回退 `parec`/`pacat` |
| `libasound.so.2` | 直接 ALSA `hw:<card>,0` 4 声道输出 | 直接 ALSA 路径不可用（源码运行需宿主提供；AppImage/tar.gz 已捆绑） |
| `libopus.so.0` | 蓝牙桥接的扬声器/麦克风 Opus 编解码 | 桥接后端无法启动，`connection=auto` 回退到裸蓝牙基础功能（源码运行需宿主提供；AppImage/tar.gz 已捆绑） |
| `librnnoise.so.0` | 可选的 RNNoise 神经网络降噪 | 自动禁用 RNNoise，其余降噪仍可用（宿主未提供且构建时未打包时） |

### PulseAudio / PipeWire 0.3.48 与 ALSA 卡匹配

- Pulse 协议路径通过 `pactl -f json list sinks/sources` 的 `alsa.card`、`alsa.card_name`、`alsa.long_card_name` 与 `api.alsa.*` 等属性匹配 ALSA 卡；`pactl` 子进程强制 `LC_ALL=C`，当旧版 PulseAudio 不支持 `-f json` 或 JSON 输出非法时自动回退解析 `pactl list` 文本输出。多个候选无法唯一匹配时返回不可用而不是猜错设备。
- 探测阶段会实际校验 `pactl` 可枚举端点（JSON 或文本回退），枚举失败时 `envcheck`/UI 报告不可用原因而不是误报 OK。
- PipeWire 0.3.48 的 `pw-cat` 不支持 `--raw` 与 `-P/--properties`。这只影响纯 PipeWire 原生降级路径；Pulse 路径使用 `pacat`/`parec`（Ubuntu 22.04 的 PulseAudio 与 `pipewire-pulse` 均适用，源码运行需安装 `pulseaudio-utils`）。
- PipeWire 原生路径的节点匹配支持 `api.alsa.path`（`hw:`、`plughw:`、`front:`、`sysdefault:`、`default:`、`dmix:`、`dsnoop:`、`plug:`，以及 `CARD=...`、`hw:CARD=...,DEV=...` 等形式）和 `api.alsa.card`、`api.alsa.pcm.card`、`api.alsa.card.id`、`api.alsa.pcm.card.id`、`api.alsa.card.name`、`api.alsa.pcm.card.name`、`api.alsa.card.longname`、`api.alsa.pcm.card.longname` 等属性。
- 打包产物（AppImage/tar.gz）启动外部命令时会清除 `LD_LIBRARY_PATH`、`LD_PRELOAD`、`LD_AUDIT`、`GCONV_PATH`、`LOCPATH`、`PYTHONPATH`、`PYTHONHOME`、`GI_TYPELIB_PATH`、`GSETTINGS_SCHEMA_DIR`、`GDK_PIXBUF_MODULE_FILE`、`PYTHONSAFEPATH`、`DS5_LIB_DIR`，避免捆绑库干扰宿主的 PipeWire/PulseAudio 工具；`XDG_RUNTIME_DIR`、`DBUS_SESSION_BUS_ADDRESS`、`PULSE_SERVER`、`DISPLAY` 等会话变量保持不变。内置音频工具由 `usr/bin/` 下的自定位 wrapper 执行，wrapper 会重新设置 AppDir 的 `LD_LIBRARY_PATH`，并在对应目录存在时设置 `PIPEWIRE_MODULE_DIR`、`SPA_PLUGIN_DIR`、`PIPEWIRE_CONFIG_DIR`。

### 降级矩阵

| 环境 | 系统音频 → 握把触觉 | 虚拟降噪麦克风（`ds5-mic-dn`） | HID/电量/扬声器硬件控制 | 蓝牙桥接（含虚拟声卡/麦克风） |
| --- | --- | --- | --- | --- |
| PulseAudio 或 `pipewire-pulse` + 会话管理器 + `pactl`/`parec`/`pacat` | 支持 | 支持（`pactl load-module module-null-sink`） | 支持 | 支持（需要 `vhci-hcd`、`hid_generic` 与 `libopus`） |
| 纯 PipeWire（无 `pipewire-pulse`）+ `pw-cli`/`pw-dump` + 支持 `--raw`/`-P` 的 `pw-cat` | 不支持（原生监听暂未实现；事件触觉仍可用） | 支持（`pw-cli` null sink + `pw-cat`） | 支持 | 支持（需要 `vhci-hcd`、`hid_generic` 与 `libopus`） |
| 纯 ALSA（无 PulseAudio/PipeWire） | 不可用；事件触觉可经直接 ALSA 4 声道输出（需声卡空闲） | 不可用 | 支持 | 支持（需要内核 `hid_generic`、`snd-usb-audio`、`libopus`） |
| 仅有原生 PipeWire 但 `pw-cat` 不支持 `--raw`/`-P`（如 0.3.48） | 不可用；事件触觉/输出可回退直接 ALSA | 不可用 | 支持 | 支持 |
| 远程 `PULSE_SERVER`（非本地连接） | 不用于本地监听；回退直接 ALSA 输出/事件触觉 | 不可用 | 支持 | 支持 |

说明：

- 系统监听失败或监听进程退出不会关闭音频输出，也不影响由固定 10 ms 时钟驱动的事件触觉；状态中的 `monitor`/`monitor_error` 会显示监听不可用原因。
- 源码运行需要宿主提供 `libopus`；AppImage/tar.gz 已捆绑 `libopus`。`vhci-hcd`、`hid_generic`、`snd-usb-audio` 等内核模块始终由宿主内核提供。
- 在蓝牙桥接模式下，虚拟 USB 麦克风的降噪/RNNoise/噪声门链路由桥接后端直接处理，不依赖音频服务器或虚拟 sink；虚拟 USB 声卡由内核 `snd-usb-audio` 提供。
- 默认输出与上混隔离：引擎不强制把 DualSense 设为默认输出，而是监听当前默认 sink；仅当设备接入时 Pulse 协议 switch-on-connect 自动切换默认输出到 DualSense，才恢复设备接入前的默认 sink，之后用户手动选择不会被覆盖。若默认输出仍为 DualSense，界面提示立体声会上混到后声道并与触觉叠加，并允许手动切换输出。sink 音量与静音按用户设置尊重（不强制音量）；四声道监听使用显式 `front-left,front-right,rear-left,rear-right` 通道映射，检测到 4 声道/虚拟 DualSense sink 时拒绝 2 声道下混，DSP 只消费前两声道；虚拟麦克风 null sink 创建后如被切换为默认输出也会恢复之前的默认 sink。
- 桥接延迟参数：0x36 控制器音频配置块默认缓冲深度（byte 9）为 `0x20`（约 40 ms，保留按构建覆盖与 `latency` 构造参数供 VM A/B 对比）；Opus 扬声器编码默认 complexity 5、10 ms 帧、160 kbit/s CBR；应用侧 ISO 输出/HID 输入队列与待发 Opus/触觉包队列保持保守深度（4/4/3），待真机丢包统计再调整。
- 缺少 `pactl`/`parec`/`pacat`、`pw-cat`、`libasound`、`librnnoise` 时，对应功能会自动降级或禁用，应用仍可运行，`envcheck` 会显示能力与原因。
- 直接 ALSA 输出会独占 `hw:<card>,0`；若桌面音频服务仍占用声卡可能报 busy，此时优先使用 Pulse 或原生 PipeWire 路径。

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

- 蓝牙桥接使用 `vhci-hcd` 的 `/sys/devices/platform/vhci_hcd.*/{attach,detach,status}`，读取 raw 蓝牙 `0x31` 报告并通过 USB/IP 提供虚拟 USB 复合设备；内核再绑定 `hid_playstation` 与 `snd-usb-audio`。桥接启动时通过 root helper（`/usr/local/libexec/dualsense-linux-hid-driver`，sudoers 仅授权该 helper，helper 仅接受 `switch` 子命令）临时把物理蓝牙 DualSense/Edge 从 playstation 切到 hid-generic，等待新 input/hidraw 节点属主就绪（避免 udev 异步 chown 竞态）后抓取/隐藏物理输入节点；停止时恢复 playstation 绑定与节点权限。必需的 joystick 事件节点权限持续未就绪会中止启动；恢复失败会保留待恢复状态供后续 `stop()` 重试，并合并到桥接错误/状态中展示。缺少 `vhci-hcd` 或 `hid_generic` 时桥接失败，`connection=auto` 会回退到裸蓝牙手柄的基础功能（无虚拟声卡/触觉/虚拟麦克风）。
- 系统权限配置由 `setup_root.sh` 完成：AppImage 首次运行的授权引导或 `--setup-root`、tar.gz 的 `install.sh`、`tools/install-source.sh` 都会以 root 执行该脚本；也可手动 `sudo tools/setup_root.sh`。脚本会加载 `vhci-hcd`（失败则中止并提示 Debian/Ubuntu 的 `linux-modules-extra`）与 `hid_playstation`/`hid_generic`（失败只警告），写入 `/etc/modules-load.d/dualsense-linux.conf`（含 `hid_generic`）、udev 规则（`LIBINPUT_IGNORE_DEVICE` 与 `0003:`/`0005:` 分权）、权限 helper、严格 HID 驱动 helper 及 sudoers 规则；详见 [building.md](building.md)。
- 无 systemd 的发行版不会安装开机 oneshot 服务，脚本会给出警告；udev 规则仍会安装（若存在 `udevadm` 会重载规则并触发事件），vhci 权限在脚本运行时立即应用。无 `udevadm` 时不会立即重载/触发 udev 规则。
- DualSense Edge（PID `0x0df2`）支持范围：
  - 设备枚举（`ds5/device.py` 按 `054c:0ce6`/`054c:0df2` 识别）、音频卡识别（`ds5/audio.py`）、界面模型显示为 "DualSense Edge"。
  - 输入报告额外按键解析为 `fn1`、`fn2`、`paddle_left`、`paddle_right`；USB 报告位于 `raw[10]` 的 bit 4–7，蓝牙报告位于 `raw[11]` 的 bit 4–7（对应公共块第 10 字节）。这是应用直接解析 raw hidraw 报告实现的，不依赖内核 evdev 的按键映射。
  - 蓝牙桥接仍虚拟为标准 DualSense（`054c:0ce6`，见 `ds5/usbip/descriptors.py`），不伪装 Edge 描述符，也不提供 Edge Profile 或扳机死区配置。
  - 内核侧：Ubuntu 22.04 的 `5.15.0-60.66+` 已回移 Edge 初始支持；通过内核 evdev 使用额外按键需要 Linux 7.2+（或 DKMS 补丁）。由于本应用读取 raw hidraw 报告，额外按键解析不受该内核版本限制。

## 打包产物与系统配置

- AppImage 与 tar.gz 共用自包含 AppDir：捆绑 Python、GTK4/libadwaita、PyGObject、numpy/scipy、`libasound.so.2`、`libopus.so.0`，以及 Pulse 协议主路径所需的 `pactl`/`parec`/`pacat` 客户端工具及共享库（wrapper 自定位加载 AppDir 库并条件导出 PipeWire 目录变量）；构建机可用时还包含 `librnnoise`、可选 `pw-cli`/`pw-dump`/`pw-cat` 与 PipeWire 客户端模块/SPA 插件/配置（`usr/lib/pipewire-0.3`、`usr/lib/spa-0.2`、`usr/share/pipewire`）。构建时缺少 `libasound`/`libopus` 或 `pactl`/`parec`/`pacat` 会失败并给出包名提示；缺少 `librnnoise`、`pw-cli`/`pw-dump`/`pw-cat` 或 PipeWire 模块/SPA 目录仅警告。不打包内核模块、udev 规则、GPU/图形驱动库或 glibc 核心库。
- 仅真实 AppImage 运行时（`APPIMAGE` 环境变量非空）首次运行自动写入用户级桌面入口与图标（`~/.local/share/applications`、`~/.local/share/icons/hicolor`）；检测到系统权限未配置时会弹出一次授权引导，点击“立即配置”通过 pkexec/sudo 执行内置 `setup_root.sh`，无需再手动解包 AppImage 运行 `setup_root.sh`。tar.gz 安装或直接运行 AppDir（仅设置 `APPDIR`）不会自动集成桌面或弹出权限引导。命令行支持 `--version`、`--check`（宿主环境检测报告与当前发行版修复命令）、`--setup-root`（手动配置系统权限）、`--uninstall-system`（移除系统级配置）。
- tar.gz 的 `install.sh` 自动完成用户级安装、桌面文件/图标并通过 sudo/pkexec 执行 `setup_root.sh`；支持 `--no-root`、`--setup-root`、`--uninstall`，请以普通用户运行安装/卸载（root 会被拒绝，`--setup-root` 才允许 root）。安装后应用目录不保留 `install.sh`，卸载需在保留的发行目录中执行 `./install.sh --uninstall`，或运行 `~/.local/share/dualsense-linux/app/usr/share/dualsense-linux/tools/setup_root.sh --uninstall` 处理系统部分。安装布局与卸载细节见 [building.md](building.md)。
- 打包产物仍依赖宿主内核模块（`vhci-hcd`、`hid_playstation`、`hid_generic`、`snd-usb-audio`）、udev/logind、音频服务（PulseAudio/pipewire-pulse，或纯 PipeWire/ALSA 自动降级）、BlueZ、显示服务器、GPU 驱动与 glibc；缺失的内核模块、库、命令等可由 `--check` 报告并给出修复命令与实际音频后端能力。首次配置系统权限仍需 root（由上述引导/选项自动或手动完成）。
- glibc 与构建基线：AppImage 与 tar.gz 不打包 glibc 核心库，内置二进制要求宿主 glibc 不低于构建机；发布产物在 Ubuntu 22.04（glibc 2.35）构建并强制 `DS5_ENFORCE_BASELINE=1`/`--release` 检查。普通本地构建在高 glibc 系统上仅警告，产物可能无法在 Ubuntu 22.04 运行；详见 [building.md](building.md)。
- AppImage runtime：Release 固定使用静态链接的 `type2-runtime` 20251108（SHA256 校验），不依赖宿主 `libfuse2`；挂载仍需要内核 FUSE 支持（现代发行版默认自带）与 `fusermount3`（通常由 `fuse3` 提供）。若挂载失败可改用 `--appimage-extract-and-run` 或 tar.gz + `install.sh`；本地用旧版 appimagetool/未指定 runtime 构建的产物可能仍需 `libfuse2`。
- Flatpak 沙箱无法写 sysfs、加载内核模块、安装 udev 规则或抓取 evdev，不适合本应用（尤其蓝牙桥接）。WSL2、Android 容器和纯容器环境未验证，预计严重降级或不可用。

## 许可与第三方声明

发布包（AppImage 与 tar.gz）在 `usr/share/doc/dualsense-linux/` 中随附 `VERSION`、`LICENSE`、`README.md`、`THIRD_PARTY_NOTICES.md` 与 `LICENSES/`（含 `PS5Haptics-MIT.txt`），AppDir 根目录另有 `LICENSE`。项目自身为 MIT 许可，见仓库 [LICENSE](../LICENSE)；AppImage 等产物可能捆绑的第三方组件及许可义务见 [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md)，PS5Haptics 的 MIT 许可证全文见 [LICENSES/PS5Haptics-MIT.txt](../LICENSES/PS5Haptics-MIT.txt)。发布前应以实际 AppDir 文件清单核对第三方组件清单。
