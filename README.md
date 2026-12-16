# DualSense Linux

DualSense Linux 是面向 Linux 桌面的 DualSense / DualSense Edge 控制面板与工具集。它用 Python + GTK4/libadwaita 提供一个图形控制面板，并在应用内管理蓝牙手柄到虚拟 USB 手柄的桥接、系统音频到握把的触觉合成、手柄扬声器控制、麦克风降噪（含可选 RNNoise）和系统托盘。

项目当前包含：

- `ds5/`：手柄访问、HID 协议、蓝牙桥接与 USB/IP 虚拟设备、音频与 DSP、麦克风降噪、配置与 CLI。
- `ui/`：GTK4 + libadwaita 控制面板和无额外依赖的 StatusNotifierItem 系统托盘。
- `data/`：应用图标和 `.desktop` 桌面文件。
- `tools/`：`setup_root.sh`（root 权限初始化脚本）和 `build_appimage.sh`（AppDir/AppImage 构建脚本）。
- `tests/`：单元测试。

## 主要功能

- **蓝牙 → 虚拟 USB 桥接**：蓝牙连接的 DualSense 通过 USB/IP 暴露为虚拟 USB 复合设备（含 UAC1 音频、麦克风和 HID），由内核的 `hid-playstation` 与 `snd-usb-audio` 接管；同时抓取蓝牙 HID 产生的重复 evdev 节点，避免游戏同时看到两个手柄。应用内可开启/关闭自动桥接（`bridge_auto`）。
- **音频触觉**：捕获系统当前输出（通过 `parec`/`pw-cat` 监听监视源），由 numpy + scipy DSP（`scipy.ndimage.median_filter` 等）合成为握把振动。只影响“系统声音 → 握把”的合成，不改变游戏的原生振动或手柄原生音频触觉。
- **手柄扬声器控制**：控制手柄扬声器/耳机输出硬件开关、输出路由（扬声器/耳机）、音量（0–100%）和前置增益硬件档位（preamp 0–7，非 dB/%）。
- **麦克风降噪**：高通 + 频谱降噪 + 噪声门 + 可选 RNNoise 神经网络降噪（`librnnoise`，可独立开关）。可创建 PipeWire 虚拟降噪麦克风（`ds5-mic-dn`）供其他应用使用；在蓝牙桥接下还会解码控制器发送的 Opus 麦克风帧并通过虚拟 USB 麦克风提供。
- **系统托盘与最小化到托盘**：通过 D-Bus `StatusNotifierItem` 实现托盘图标和“显示窗口/退出”菜单，无需 AppIndicator 或 GTK3 绑定。可在面板中开启“关闭时最小化到托盘”（配置键 `minimize_to_tray`，默认关闭）；窗口关闭时若托盘可用则隐藏到后台。没有 `StatusNotifierWatcher` 的桌面环境（未安装 GNOME AppIndicator 扩展等）会自动视为托盘不可用。
- **GTK4 控制面板**：总览、扬声器、麦克风三个页面，实时显示手柄连接/电量/音频链路/蓝牙桥接/麦克风状态，并保存设置。
- **命令行诊断**：`./ds5ctl devices`、`./ds5ctl status`。

配置以 JSON 保存在 `~/.config/dualsense-linux/config.json`（遵循 `XDG_CONFIG_HOME`）。

## 系统要求与权限

### 基础环境

- Linux，架构与所运行的构建产物一致（AppImage 按构建机 `uname -m` 映射为 `x86_64` 或 `aarch64`）。
- 内核模块：`vhci-hcd`（USB/IP 虚拟主机控制器）和 `hid_playstation`（DualSense HID 驱动）。蓝牙虚拟 USB 桥接以及内核手柄/声卡绑定依赖它们。
- 蓝牙：BlueZ 及桌面环境提供的蓝牙配对能力（应用通过 hidraw/sysfs 操作设备，不负责蓝牙配对界面）。
- 音频：PipeWire（推荐，含 PulseAudio 兼容层）或 PulseAudio。音频路径调用外部命令 `pactl`、`parec`、`pw-cli`、`pw-dump`、`pw-cat`（代码中后端名为 `pwcat`）：
  - `pactl`/`parec` 用于默认设备、DualSense 端点发现、系统音频监听和麦克风捕获。
  - `pw-cli` 用于创建/销毁 PipeWire 虚拟 sink（虚拟降噪麦克风）。
  - `pw-dump` 用于 PipeWire 端点/节点发现、按 ALSA 卡/设备路径定位节点，以及 `pw-cli` 不可用时的节点查询回退。
  - `pw-cat` 可作为捕获 `parec` 不可用时的替代后端。
  - 直接 ALSA 播放路径通过 `ctypes` 加载系统 `libasound.so.2`（alsa-lib）。
- 输入权限：当前桌面用户需要对 DualSense 的 `/dev/hidraw*` 和 `/dev/input/event*` 具有读写权限（通常由发行版 udev 规则、`uaccess` 或 `plugdev` 组提供）。

> 注意：当前 `tools/setup_root.sh` 只为 DualSense 的 input 节点添加了 udev `uaccess` 规则，尚未内置 `/dev/hidraw*` 的 udev 权限规则。若系统中没有其他规则（例如 Steam 的 `steam-devices` 或发行版自带的游戏手柄规则）授予 `054c:0ce6` / `054c:0df2` hidraw 节点的桌面用户读写权限，需要自行添加规则（例如 `SUBSYSTEM=="hidraw", ATTRS{idVendor}=="054c", ATTRS{idProduct}=="0ce6|0df2", MODE="0660", TAG+="uaccess"`）或将用户加入可访问该节点的组。

### 兼容性与已知限制

仅在 Arch Linux + KDE Plasma (Wayland) + PipeWire/pipewire-pulse + 内核 7.3 上实际运行验证。其他桌面、显示服务器、发行版和音频栈尚未实机验证；根据当前代码，预期表现如下：

- **桌面 / 显示服务器**：界面基于 GTK4 + libadwaita，需要 **libadwaita >= 1.4**（代码使用了 `Adw.ToolbarView`、`Adw.SwitchRow` 等 1.4 才引入的接口）。Ubuntu 22.04、Debian 12、Mint 21 等自带 libadwaita 1.1/1.2 的系统，源码运行会在窗口构造阶段失败，需要更新软件栈或使用已打包新版 libadwaita 的产物。代码没有 KDE 或 Wayland 专用 API，X11 与 Wayland 理论上都可用，但 X11 和其他 Wayland 混成器尚未实测。
- **系统托盘**：依赖桌面提供 `StatusNotifierWatcher`（`org.kde.StatusNotifierWatcher` / `org.freedesktop.StatusNotifierWatcher`）。GNOME 默认没有，需要安装 AppIndicator 扩展；XFCE、Cinnamon、MATE、LXQt、Budgie 以及 i3/sway 等需要各自面板的托盘插件或 waybar/polybar 等宿主。没有 watcher 时“关闭时最小化到托盘”不会生效，关闭窗口会正常退出，窗口不会消失找不回。
- **音频栈**：完整体验（系统音频 → 握把触觉、PipeWire 虚拟降噪麦克风）需要 PipeWire + `pipewire-pulse` + WirePlumber，并同时提供 `pactl`、`parec`、`pw-cli`、`pw-dump`、`pw-cat`；`pactl -f json` 需要 PulseAudio 兼容接口 >= 15。仅 PulseAudio 时，手柄基础输入/电量、扬声器硬件控制仍可用，系统音频触觉和虚拟麦克风不可用或受限；仅 ALSA 或缺少 `pactl` 时，音频管线可能直接失败（连 ALSA 直通后备也会被放弃），只剩基础手柄/扬声器控制。缺少 `pw-cat`、`libasound` 或 `librnnoise` 时对应功能会降级或自动禁用，但应用仍可运行。
- **蓝牙桥接**：需要内核可加载 `vhci-hcd`（代码使用 `/sys/devices/platform/vhci_hcd.0/{attach,detach,status}`）、`hid_playstation`、`libopus` 和内核 `snd-usb-audio`。缺少 `vhci-hcd` 时桥接失败，`connection=auto` 会回退到裸蓝牙手柄的基础功能（无虚拟声卡/触觉/虚拟麦克风）。当前 `setup_root.sh` 在 `modprobe vhci-hcd` 失败或系统没有 systemd/udev 时（`systemctl` 步骤）会中止，需要按相同内容手动完成模块加载与权限配置；无 systemd/无 udev/logind 的发行版（如 Devuan、容器）不在脚本支持范围内。
- **虚拟化/沙箱**：Flatpak 沙箱无法写 sysfs、加载内核模块或抓取 evdev，不适合蓝牙桥接；WSL2、Android 容器、纯容器环境未验证，预计严重降级或不可用。
- **源码启动脚本**：`ds5ui` 与 `ds5ctl` 都假定虚拟环境位于仓库根目录 `.venv`，但 Python 版本假设不同：`ds5ui` 硬编码使用 `/usr/bin/python3` 并将 `.venv/lib/python3.14/site-packages` 放入 `PYTHONPATH`，因此要求系统 `/usr/bin/python3` 与虚拟环境均为 Python 3.14；`ds5ctl` 直接运行 `.venv/bin/python`（由虚拟环境解析自身 site-packages），不硬编码 Python 版本，只要该虚拟环境的 Python 与 numpy/scipy 可用即可。其他 Python 版本下从源码运行 `ds5ui` 需要调整 `ds5ui` 的路径/启动方式，或者直接使用 AppImage。
- **AppImage**：不能内置内核模块、udev 规则或 root 初始化，仍需用户手动执行 `setup_root.sh`；构建机 glibc 版本决定宿主最低 glibc（见“构建 AppImage → 兼容性注意事项”）。

### `sudo tools/setup_root.sh` 的作用

首次使用前在仓库根目录运行一次（需要 root）：

```sh
sudo tools/setup_root.sh
```

脚本会：

- 加载 `vhci-hcd` 和 `hid_playstation`，写入 `/etc/modules-load.d/dualsense-linux.conf`，使开机自动加载。
- 将 `/sys/devices/platform/vhci_hcd.0/{attach,detach}` 以及
  `/sys/bus/hid/drivers/{playstation,hid-generic}/{bind,unbind}` 设为桌面用户可写；
  安装 `/usr/local/libexec/dualsense-linux-perms.sh` 和 udev 规则
  `/etc/udev/rules.d/60-dualsense-linux-perms.rules`，在 HID 设备/驱动变化时自动恢复权限。
- 为 DualSense 的输入节点添加 udev `TAG+="uaccess"`，让桌面用户能访问其全部 evdev 节点（包括运动传感器和触摸板）。
- 安装并启用 `dualsense-linux-perms.service` systemd oneshot 服务，开机重新应用权限。
- 立即执行一次权限修复；脚本可重复运行以修复属性。

脚本不会自动安装任何软件包，也不会自动下载内容。

## 安装方式 A：AppImage（推荐）

AppImage 内置了 Python 运行时和标准库、GTK4、libadwaita、PyGObject/GI typelibs、numpy、scipy、librnnoise（构建机存在时）、libopus（构建机存在时）、GSettings schemas、gdk-pixbuf 加载器、图标和桌面文件，因此不需要系统安装这些 Python/GTK 依赖。宿主仍需提供 glibc、核心图形/GPU 驱动库、音频命令行工具（`pactl`/`parec`/`pw-cli`/`pw-dump`/`pw-cat`）、`libasound.so.2`（直接 ALSA 路径）、BlueZ 以及下面的 root 权限初始化。

从项目 Releases 页面下载对应架构的 AppImage（或使用下方“构建 AppImage”自行生成），然后：

```sh
chmod +x DualSense-Linux-x86_64.AppImage
./DualSense-Linux-x86_64.AppImage
```

- AppImage 的挂载运行需要 FUSE2 兼容库（Arch：`fuse2`；Debian/Ubuntu：`libfuse2` 或对应版本包；Fedora：`fuse-libs`）。如果系统没有 FUSE 或无法挂载，可用：
  ```sh
  ./DualSense-Linux-x86_64.AppImage --appimage-extract-and-run
  ```
- 首次使用蓝牙虚拟 USB 桥接等功能前，仍需运行一次 root 初始化脚本。脚本的源文件在仓库 `tools/setup_root.sh`；本仓库构建出的 AppImage 也在内部 `usr/share/dualsense-linux/tools/setup_root.sh` 放置了同一份脚本，可直接从 AppImage 提取：
  ```sh
  # 从仓库获取
  sudo tools/setup_root.sh

  # 或者从 AppImage 中提取后运行（提取到当前目录的 squashfs-root/）
  ./DualSense-Linux-x86_64.AppImage --appimage-extract
  sudo squashfs-root/usr/share/dualsense-linux/tools/setup_root.sh

  # 如果运行的是本地构建的 AppDir
  sudo build/AppDir/usr/share/dualsense-linux/tools/setup_root.sh
  ```
- 配置仍保存在用户目录的 `~/.config/dualsense-linux/config.json`，升级 AppImage 不会丢失设置。
- AppImage 在构建机存在 `librnnoise`/`libopus` 时会将它们打包进 `usr/lib`；若构建机缺少其中一个，应用仍可运行，但对应的 RNNoise 降噪或蓝牙桥接 Opus 功能需要宿主提供该库（否则不可用），也可重新在装有对应库的机器上构建。蓝牙桥接的 Opus 功能通过 `ctypes` 动态加载 `libopus.so.0`，不会出现在 `ldd` 闭包中，因此由构建脚本显式打包。
- **桌面菜单/图标集成（可选）**：AppImage 本体不会自动把 `.desktop` 与图标安装到桌面菜单。可使用 AppImageLauncher 等第三方集成工具（本仓库未测试这些工具），或解包后手动安装：
  ```sh
  ./DualSense-Linux-x86_64.AppImage --appimage-extract
  mkdir -p ~/.local/share/applications ~/.local/share/icons/hicolor
  cp squashfs-root/dev.hpsy.DualSense.desktop ~/.local/share/applications/
  cp -a squashfs-root/usr/share/icons/hicolor/. ~/.local/share/icons/hicolor/
  # 该 desktop 文件中的 Exec=ds5ui 依赖 PATH 中的 ds5ui；
  # 请编辑安装后的 .desktop 文件，将 Exec 改为 AppImage（或解包后 AppRun）的绝对路径
  ```
  也可以不安装菜单项而直接运行 AppImage。

## 安装方式 B：从源码运行

以下包名供常见发行版参考，具体包名可能随发行版版本变化；请以本地软件源为准。

### Arch Linux

```sh
sudo pacman -S --needed python python-gobject gtk4 libadwaita librsvg \
    gdk-pixbuf2 glib2 gsettings-desktop-schemas rnnoise opus bluez \
    pipewire pipewire-pulse pipewire-audio libpulse
```

说明：`pw-cat` 由 `pipewire-audio` 提供，`pw-cli`/`pw-dump` 由 `pipewire` 提供，`pactl`/`parec` 由 `libpulse` 提供；`opus` 提供 `libopus.so.0`（蓝牙桥接 Opus 编解码需要）；`rnnoise` 为可选（提供 `librnnoise.so.0`）。直接 ALSA 路径还需要系统 `libasound.so.2`。

### Ubuntu / Debian

```sh
sudo apt update
sudo apt install python3 python3-venv python3-pip python3-gi python3-gi-cairo \
    gir1.2-gtk-4.0 gir1.2-adw-1 libgtk-4-1 libadwaita-1-0 \
    librsvg2-2 librsvg2-common libgdk-pixbuf-2.0-0 libglib2.0-bin \
    gsettings-desktop-schemas bluez \
    pipewire pipewire-pulse pipewire-bin pulseaudio-utils libopus0
```

说明：`libopus0` 提供 `libopus.so.0`（蓝牙桥接 Opus 编解码需要）；若发行版仓库提供 `librnnoise0`（或相应库包），可一并手动安装以启用 RNNoise；没有时 RNNoise 自动不可用。`pw-cli`/`pw-cat`/`pw-dump` 通常由 `pipewire-bin` 提供，`pactl`/`parec` 由 `pulseaudio-utils` 提供。直接 ALSA 路径还需要系统 `libasound.so.2`。

### Fedora

```sh
sudo dnf install python3 python3-pip python3-gobject gtk4 libadwaita \
    librsvg2 gdk-pixbuf2 glib2 gsettings-desktop-schemas bluez \
    pipewire pipewire-utils pulseaudio-utils opus
```

说明：`opus` 提供 `libopus.so.0`（蓝牙桥接 Opus 编解码需要）；如软件源提供 `rnnoise`/`librnnoise` 包可手动安装；`pw-dump`/`pw-cli`/`pw-cat` 由 `pipewire`/`pipewire-utils` 提供，`pactl`/`parec` 由 `pulseaudio-utils` 提供；若 GTK4/libadwaita 的 typelib 被拆分为单独数据包，请安装对应的 GIR/typelib 运行时包。直接 ALSA 路径还需要系统 `libasound.so.2`。

### Python 虚拟环境与运行

在项目根目录创建虚拟环境并安装 `numpy`、`scipy`（`ds5/dsp.py` 的音频 DSP 与测试需要；`onnxruntime` 不使用）：

```sh
python3 -m venv .venv
.venv/bin/pip install numpy scipy
```

> 当前 `ds5ui` 与 `ds5ctl` 都假定 `.venv` 在仓库根目录，但 Python 版本要求不同：
> - `ds5ui` 硬编码使用 `/usr/bin/python3` 与 `.venv/lib/python3.14/site-packages`，因此要求系统 `/usr/bin/python3` 与虚拟环境均为 Python 3.14；系统 Python 不是 3.14 时请相应调整 `ds5ui` 的路径/启动方式，或直接使用 AppImage。
> - `ds5ctl` 直接执行 `.venv/bin/python`，不硬编码 Python 版本；只要该虚拟环境的 Python 可用且已安装 numpy/scipy 即可。

运行图形面板和命令行诊断：

```sh
./ds5ui
./ds5ctl status
./ds5ctl devices
```

可选：安装桌面文件与图标，使应用出现在桌面菜单中：

```sh
mkdir -p ~/.local/share/applications ~/.local/share/icons/hicolor
cp data/applications/dev.hpsy.DualSense.desktop ~/.local/share/applications/
cp -a data/icons/hicolor/. ~/.local/share/icons/hicolor/
# desktop 文件中的 Exec=ds5ui 依赖 PATH 中存在 ds5ui：
# 将仓库根目录加入 PATH，或编辑 ~/.local/share/applications/dev.hpsy.DualSense.desktop，
# 把 Exec=ds5ui 改为 ds5ui 的绝对路径
# 可选：刷新桌面数据库与图标缓存（命令不可用或失败可忽略）
update-desktop-database ~/.local/share/applications 2>/dev/null || true
gtk-update-icon-cache -f -t ~/.local/share/icons/hicolor 2>/dev/null || true
```

运行单元测试（在仓库根目录，激活虚拟环境后）：

```sh
source .venv/bin/activate
python -m unittest discover -s tests
```

或直接使用 `.venv/bin/python -m unittest discover -s tests`。

## 构建 AppImage

`tools/build_appimage.sh` 是 bash 脚本（`set -euo pipefail`），只使用本机已经安装的工具和库，**不会自动下载或安装任何外部依赖/工具**（不会自动获取 appimagetool、runtime、Python 等）。缺少必要条件时会打印手动安装提示并以非零退出。`--appdir-only` 不依赖 appimagetool，可仅生成并验证 `build/AppDir`（包含运行时导入自检，成功退出 0；自检失败以非零退出）。

### 需要用户手动安装的构建依赖

- **appimagetool**：默认从 `PATH` 查找 `appimagetool`，也可用环境变量 `APPIMAGETOOL=/path/to/appimagetool` 指定。Arch 用户可从 AUR 安装（如 `paru -S appimagetool` 或 `yay -S appimagetool`），或手动从 AppImageKit 官方 Releases 下载对应架构的 AppImage，`chmod +x` 后放入 `PATH`/指定 `APPIMAGETOOL`。脚本不会替你下载。
- **squashfs-tools**：提供 `mksquashfs`（Arch `squashfs-tools`；Debian/Ubuntu `squashfs-tools`；Fedora `squashfs-tools`）。
- **GTK4 与 libadwaita 共享库/typelib 及 PyGObject**：Arch `gtk4 libadwaita python-gobject`；Debian/Ubuntu `libgtk-4-1 libadwaita-1-0 gir1.2-gtk-4.0 gir1.2-adw-1 python3-gi`；Fedora `gtk4 libadwaita python3-gobject`。
- **librsvg**：提供 SVG 图标/加载器支持（Arch `librsvg`；Debian/Ubuntu `librsvg2-2`；Fedora `librsvg2`）。
- **gdk-pixbuf2**：共享库及（宿主存在外部 loaders 时需要）`gdk-pixbuf-query-loaders`（Arch `gdk-pixbuf2`；Debian/Ubuntu `libgdk-pixbuf-2.0-0 libgdk-pixbuf-2.0-dev`；Fedora `gdk-pixbuf2`/`gdk-pixbuf2-devel`）。
- **GLib/GSettings**：schemas 目录与 `glib-compile-schemas`（Arch `glib2 gsettings-desktop-schemas`；Debian/Ubuntu `libglib2.0-bin gsettings-desktop-schemas`；Fedora `glib2 gsettings-desktop-schemas`）。
- **librnnoise**（可选但推荐）：Arch `rnnoise`；Debian/Ubuntu 视仓库提供 `librnnoise0`；Fedora 视仓库提供 `rnnoise`/librnnoise 包。宿主没有 `librnnoise.so.0` 时脚本会打印警告并继续，生成缺少 RNNoise 的 AppDir。
- **libopus**（可选但推荐）：Arch `opus`；Debian/Ubuntu `libopus0`；Fedora `opus`。宿主提供 `libopus.so.0`（或 `libopus.so`）时脚本会将其打包为 `usr/lib/libopus.so.0` 并纳入动态库闭包；没有时打印警告并继续，生成的 AppDir 不包含 libopus（蓝牙桥接 Opus 功能需宿主提供或不可用）。
- **Python + numpy + scipy**：完整 Python 3 标准库、系统 site-packages 中的 `gi`，以及项目 `.venv`（或系统 Python）中的 `numpy`、`scipy`（不打包 `onnxruntime`）。脚本通过所选 Python 的 `sysconfig` 自动查询系统与 `.venv` 的 `site-packages` 路径；可用 `PYTHON=/path/to/python3` 覆盖默认的 `/usr/bin/python3`。脚本会先查询每个解释器（所选 Python、`/usr/bin/python3`、`.venv/bin/python`）的 `major.minor`，只使用与所选构建 Python 版本相同的解释器 site-packages；`.venv` 的路径仅匹配 `lib/python<ver>/site-packages`（及 `lib64/...`），不会使用 `python*` 通配其他 ABI 版本。
- 若需要直接运行 AppImage 或 `appimagetool` 的 AppImage 版本，通常还需要 FUSE2 兼容库（Arch `fuse2`；Debian/Ubuntu `libfuse2` 或对应版本包；Fedora `fuse-libs`），否则可使用 `--appimage-extract-and-run`。

Arch 上可手动安装构建工具的参考命令（`appimagetool` 见上，不包含在 pacman 命令中）：

```sh
sudo pacman -S --needed squashfs-tools librsvg gdk-pixbuf2 gtk4 libadwaita \
    python-gobject glib2 gsettings-desktop-schemas rnnoise opus python
```

### 用法

```sh
# 只生成并验证自包含 AppDir（不需要 appimagetool；含运行时导入自检，失败以非零退出）
tools/build_appimage.sh --appdir-only

# 生成 build/AppDir 并调用 appimagetool 生成默认 AppImage
tools/build_appimage.sh

# 指定输出 AppImage 路径
tools/build_appimage.sh /path/to/DualSense-Linux-x86_64.AppImage

# 使用非 PATH 中的 appimagetool
APPIMAGETOOL=/path/to/appimagetool tools/build_appimage.sh

# 指定构建用 Python 解释器
PYTHON=/usr/bin/python3 tools/build_appimage.sh --appdir-only
```

默认输出为 `build/DualSense-Linux-<arch>.AppImage`，其中 `<arch>` 由 `uname -m` 映射为 `x86_64` 或 `aarch64`。直接运行 `build/AppDir/AppRun` 可启动生成好的 AppDir。

脚本生成的 `build/AppDir` 包含：

- `usr/share/dualsense-linux/`：应用代码 `ds5/`、`ui/`、`data/`（排除缓存、`.mimosa`、`tests` 等）、随附的 `tools/setup_root.sh`。
- `usr/bin/pythonX.Y` 与 `usr/lib/pythonX.Y/`：Python 可执行文件、完整标准库（排除 `test`、`idlelib`、`tkinter`、`turtledemo`、`ensurepip`、`lib2to3`、`site-packages`、缓存和 `_tkinter` 扩展等）以及 `gi`、`numpy`、`scipy`、`numpy.libs`、`scipy.libs`。
- `usr/lib/`：对 Python、所有扩展 `.so`、`libgtk-4`、`libadwaita-1`、gdk-pixbuf 加载器、`librsvg`、`librnnoise`、`libopus`（构建机提供时）等执行 `ldd` 得到的共享库闭包（排除 glibc 核心库和 GPU/图形驱动库，交给宿主提供）。`librnnoise.so.0` 与 `libopus.so.0` 还会按 SONAME 显式复制，供 `ctypes` 动态加载。
- `usr/lib/girepository-1.0/`、`usr/share/glib-2.0/schemas/`（重新编译）、`usr/share/icons/hicolor/` 与可选的 `usr/share/icons/Adwaita/`、桌面文件以及根目录图标/`.DirIcon`。
- `usr/lib/gdk-pixbuf-2.0/2.10.0/loaders/` 与 `loaders.cache`：若构建机存在外部加载器则复制并用 `gdk-pixbuf-query-loaders` 生成 cache，再按字面量将构建机路径替换为 `@APPDIR@`（不经过正则表达式，路径含 `. [ ] * ^ $` 等字符也安全）；没有外部加载器时生成仅含占位符的 cache（使用内置加载器）。
- 根目录 `AppRun`：解析自身所在目录，设置 `LD_LIBRARY_PATH`、`GI_TYPELIB_PATH`、`GSETTINGS_SCHEMA_DIR`、`XDG_DATA_DIRS`、`DS5_LIB_DIR`、`PYTHONHOME`、`PYTHONPATH`、`PYTHONDONTWRITEBYTECODE` 与 `PYTHONSAFEPATH=1`。运行时将 `loaders.cache` 中的 `@APPDIR@` 替换为实际目录：优先原子写入（临时文件 + `mv`，权限 0600）并复用 `$XDG_RUNTIME_DIR/dualsense-linux-pixbuf.cache`；没有可用 `XDG_RUNTIME_DIR` 时使用 `mktemp` 唯一文件；若 `mktemp` 不可用或失败则不设置 `GDK_PIXBUF_MODULE_FILE`（不会退回可预测的 `/tmp` 文件名）。最后先 `cd` 到 AppDir 根目录再 `exec` 内置 Python 运行 `ui.app`，避免从调用者当前目录（例如仓库根目录）导入同名 `ui`/`ds5` 模块。

脚本在生成 AppDir 后、输出完成提示前，会使用 AppDir 内的 `usr/bin/pythonX.Y -s` 和 AppRun 等价环境变量从 AppDir 根目录执行运行时导入自检（不启动 GUI 主循环、不需要显示会话）：确认 `gi`、`Gtk`/`Adw`/`GdkPixbuf`、`numpy`、`scipy`、`ui.app`/`ui.tray`、`ds5.rnnoise` 可从 AppDir 导入且模块文件位于 AppDir 内；确认 `GdkPixbuf` 报告支持 `png` 且能加载 AppDir 根目录的 PNG 图标；若打包了 `librnnoise.so.0`/`libopus.so.0` 则验证可加载（打包了却加载失败会判定自检失败）。自检失败时脚本以非零退出，不输出成功提示；`--appdir-only` 的“生成并验证”即包含该自检。

### 兼容性注意事项

- **glibc 版本**：AppImage 不打包 glibc 核心库（`ld-linux*`、`libc`、`libm` 等）。内置的 Python、GTK、numpy/scipy 以及打包的 librnnoise/libopus（构建机提供时）等二进制需要宿主 glibc 版本不低于构建机。为兼容较老的发行版，建议在较旧的基础系统（例如较旧的 LTS 发行版容器/虚拟机）中运行构建脚本；在较新的发行版（如滚动更新的 Arch，当前 glibc 2.44）上直接构建的产物通常只能在 glibc >= 2.44 的系统上运行，不能直接给 Ubuntu 22.04/Debian 12 等旧版使用。本仓库不声称已验证所有发行版组合；在旧基础系统构建时也需确保 libadwaita >= 1.4（或使用可提供它的软件源/自行构建）。
- **图形/GPU 库**：`libGL*`、`libEGL*`、`libGLX*`、`libGLES*`、`libOpenGL*`、`libglapi*`、`libdrm*`、`libgbm*`、`libvulkan*`、`libnvidia*`、`libcuda*` 等由宿主图形驱动提供，不打包，以避免与宿主驱动不兼容；宿主需要可用的桌面图形栈。
- **仍依赖宿主的部分**：音频外部命令（`pactl`/`parec`/`pw-cli`/`pw-dump`/`pw-cat`）、BlueZ、`libasound.so.2`（直接 ALSA 路径）、内核模块 `vhci-hcd`/`hid_playstation` 以及需要 root 权限的 `setup_root.sh` 不会被 AppImage 替代。如果构建机缺少 `librnnoise`/`libopus`，对应库也需宿主提供或另行重新构建。
- **架构**：脚本按构建机 `uname -m` 生成 `x86_64` 或 `aarch64` 名称的产物，不做交叉编译；在 x86_64 上构建的 AppImage 不能直接给 aarch64 主机使用（反之亦然）。
- **宿主命令环境**：AppRun 导出的 `LD_LIBRARY_PATH`、`GI_TYPELIB_PATH` 等变量会传递给 `pactl`/`parec`/`pw-cli`/`pw-dump`/`pw-cat` 子进程；在与构建机同版本的宿主上已验证正常，跨发行版若遇到这些命令异常，可优先排查 AppDir 库与宿主库的路径冲突。
- **构建机的 gdk-pixbuf 布局**：不同发行版的外部 loader 目录位置不同，脚本会通过 `pkg-config` 与常见路径查找；如果宿主使用内置加载器而没有外部目录，会生成空的占位 cache（当前脚本在 Arch 上即为此路径）。
