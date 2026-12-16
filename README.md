# DualSense Linux

DualSense Linux 是面向 Linux 桌面的 DualSense / DualSense Edge 控制面板与工具集，基于 Python + GTK4/libadwaita，集成蓝牙桥接、系统音频触觉、手柄扬声器控制、麦克风降噪与系统托盘。

## 功能概览

- **蓝牙 → 虚拟 USB 桥接**：把蓝牙手柄经 USB/IP 暴露为虚拟 USB 复合设备（含音频、麦克风与 HID），由内核 `hid-playstation` 与 `snd-usb-audio` 接管，并抓取重复的 evdev 节点避免游戏看到两个手柄；可在界面开关自动桥接（`bridge_auto`）。
- **系统音频触觉与事件触觉**：捕获系统播放声音，经 numpy/scipy DSP 合成为握把振动；同时提供本地 loopback JSONL 事件协议，让外部程序触发瞬态事件与持续层（见 [docs/event-protocol.md](docs/event-protocol.md)）。只影响握把合成触觉，不改变原生振动或手柄原生音频触觉。
- **手柄扬声器控制**：硬件输出开关、扬声器/耳机路由、音量（0–100%）与前置增益档位（preamp 0–7）。
- **麦克风降噪**：高通 + 频谱降噪 + 噪声门 + 可选 RNNoise；可创建 PipeWire 虚拟降噪麦克风 `ds5-mic-dn`；蓝牙桥接下还解码控制器麦克风 Opus 帧并提供虚拟 USB 麦克风。
- **桌面集成与诊断**：GTK4 控制面板（总览/扬声器/麦克风）、基于 D-Bus `StatusNotifierItem` 的托盘（`minimize_to_tray` 默认关闭）、命令行诊断 `./ds5ctl devices` / `./ds5ctl status`。
- **DualSense Edge 基础支持**：识别 PID `0x0df2`（设备枚举、音频卡、界面显示 "DualSense Edge"），解析额外 4 键 `fn1`/`fn2`/`paddle_left`/`paddle_right`。蓝牙桥接仍虚拟为标准 DualSense（`054c:0ce6`），不提供 Edge Profile/扳机死区配置。

配置保存在 `~/.config/dualsense-linux/config.json`（遵循 `XDG_CONFIG_HOME`）。

## 系统要求摘要

- Linux；使用与构建产物一致的架构（`x86_64` 或 `aarch64`）。
- 内核模块 `vhci-hcd`、`hid_playstation`（蓝牙桥接还需要内核 `snd-usb-audio`）；蓝牙配对由桌面 BlueZ 完成。
- 源码运行需要 Python 3.10+、PyGObject、GTK4、libadwaita >= 1.1（Ubuntu 22.04 兼容基线）；发行版依赖命令见 [docs/install-from-source.md](docs/install-from-source.md)。
- 完整音频功能需要 PipeWire + `pipewire-pulse` + 会话管理器（WirePlumber，或 Ubuntu 22.04 的 `pipewire-media-session`）+ `pulseaudio-utils`（`pactl`/`parec`/`pacat`）；直接 ALSA 路径需要 `libasound.so.2`；蓝牙桥接 Opus 音频需要 `libopus.so.0`；RNNoise 需要可选的 `librnnoise.so.0`。
- 首次使用需运行一次 root 初始化脚本，加载内核模块并配置 udev/vhci-hcd 权限。
- 详细版本基线、音频栈降级矩阵、Wayland/X11/托盘、内核与容器限制见 [docs/compatibility.md](docs/compatibility.md)。

## 快速开始

### 方式 A：tar.gz + install.sh（推荐，尤其 Ubuntu 22.04 默认无 FUSE）

从 Releases 下载 `DualSense-Linux-<arch>.tar.gz`，或按 [docs/building.md](docs/building.md) 自行构建，然后解压安装：

```sh
tar -xzf DualSense-Linux-x86_64.tar.gz
cd DualSense-Linux-x86_64
./install.sh
```

`install.sh` 会：

- 安装用户级文件到 `${XDG_DATA_HOME:-~/.local/share}/dualsense-linux/app`；
- 创建启动器 `~/.local/bin/dualsense-linux`、桌面文件 `dev.hpsy.DualSense.desktop` 与图标；
- 通过 `sudo`/`pkexec` 请求一次管理员权限，调用随包附带的 `setup_root.sh` 完成 root 初始化；若失败会给出提示并以非零退出，可修复后重跑 `--setup-root`。

安装后运行 `dualsense-linux` 或从桌面菜单启动（若 `~/.local/bin` 不在 `PATH`，请从菜单启动或将其加入 `PATH`）。常用选项：

```sh
./install.sh --no-root       # 仅安装用户级文件，跳过 root 初始化
./install.sh --setup-root    # 只执行 root 初始化（需要解压目录或已安装应用）
./install.sh --uninstall     # 卸载用户级文件，并尝试移除 root 系统配置
```

未执行 root 初始化时，应用可以启动，但蓝牙桥接和手柄设备权限可能不可用；也可在解压目录中手动运行 `sudo sh usr/share/dualsense-linux/tools/setup_root.sh`。

### 方式 B：AppImage

```sh
chmod +x DualSense-Linux-x86_64.AppImage
./DualSense-Linux-x86_64.AppImage
```

Ubuntu 22.04 默认没有 FUSE2 兼容库：安装 `libfuse2`（24.04 为 `libfuse2t64`）后直接运行，或使用：

```sh
./DualSense-Linux-x86_64.AppImage --appimage-extract-and-run
```

首次使用蓝牙桥接前仍需执行 root 初始化。可在仓库中运行 `sudo tools/setup_root.sh`，或从 AppImage 解包后执行：

```sh
./DualSense-Linux-x86_64.AppImage --appimage-extract
sudo squashfs-root/usr/share/dualsense-linux/tools/setup_root.sh
```

AppImage 不包含内核模块、udev 规则或 root 初始化，也不会自动安装桌面菜单项；可从解包内容手动复制 `.desktop` 与图标（见 [docs/install-from-source.md](docs/install-from-source.md)）。构建方式与宿主依赖见 [docs/building.md](docs/building.md)。

### 方式 C：从源码运行

按 [docs/install-from-source.md](docs/install-from-source.md) 安装发行版依赖（含 Arch/Ubuntu 22.04/Fedora 命令）。可选创建虚拟环境安装 numpy/scipy：

```sh
python3 -m venv .venv
.venv/bin/pip install numpy scipy
./ds5ui
./ds5ctl devices
```

`ds5ui` 与 `ds5ctl` 不强制使用 `.venv`：可用 `DS5_PYTHON=/path/to/python3` 指定解释器；否则按 `/usr/bin/python3`、`PATH` 中的 `python3`、本地 `.venv/bin/python` 顺序选择能导入所需模块的解释器（`ds5ui` 需 `gi` 与 numpy/scipy，`ds5ctl` 需 numpy/scipy；numpy/scipy 可直接导入或来自匹配 Python 版本的 `.venv/lib/pythonX.Y/site-packages` 或 `.venv/lib64/pythonX.Y/site-packages`），并把匹配版本的 `.venv` site-packages 与仓库根目录加入 `PYTHONPATH`。首次使用前同样需要运行 `sudo tools/setup_root.sh`。

## 兼容性与已知限制

- 兼容基线为 Ubuntu 22.04：Python 3.10、numpy 1.21.5、scipy 1.8.0、GTK 4.6、libadwaita 1.1、libopus 1.3.1、PipeWire 0.3.48；UI 已适配 libadwaita 1.1，X11 与 Wayland 均可运行。
- 完整功能需要 PipeWire + `pipewire-pulse` + 会话管理器 + `pulseaudio-utils`。纯 PulseAudio 或仅 ALSA 下，系统音频触觉与 PipeWire 虚拟降噪麦克风不可用（HID、扬声器控制与蓝牙桥接音频仍可用）。PipeWire 0.3.48 的 `pw-cat` 不支持 `--raw`/`-P`，程序会自动回退到 `pacat`/`parec`。
- 系统托盘依赖桌面提供 `StatusNotifierWatcher`（GNOME 需 AppIndicator 扩展等）；不可用时优雅降级，关闭窗口不会隐藏到托盘。
- Flatpak 无法写 sysfs、加载内核模块或安装 udev 规则，不适合本应用；AppImage 也不包含这些系统级配置。
- DualSense Edge 额外按键经内核 evdev 需要 Linux 7.2+（或 DKMS）；Ubuntu 22.04 的 5.15.0-60.66+ 已回移 Edge 初始支持。本应用直接解析 hidraw 报告，不受内核 evdev 映射限制。
- 更多说明见 [docs/compatibility.md](docs/compatibility.md)。

## 文档索引

- [docs/compatibility.md](docs/compatibility.md)：系统要求、Ubuntu 22.04 依赖基线、PipeWire/音频栈与降级矩阵、Wayland/X11/托盘、内核与 Edge、Flatpak/容器限制。
- [docs/install-from-source.md](docs/install-from-source.md)：Arch/Ubuntu 22.04/Fedora 包命令、虚拟环境与 `DS5_PYTHON`、源码运行、桌面文件/图标手工安装、测试命令。
- [docs/building.md](docs/building.md)：AppImage 构建（含旧 glibc 基线与 22.04 容器说明）、tar.gz 构建、安装脚本布局、`setup_root.sh` 行为与 `--uninstall`。
- [docs/event-protocol.md](docs/event-protocol.md)：本地事件触觉协议（loopback JSONL、事件/变体/强度/声像、layer 租约、客户端示例）。

## 开发与测试

运行单元测试：`.venv/bin/python -m unittest discover -s tests`（或激活虚拟环境后 `python -m unittest discover -s tests`；部分集成测试在没有手柄或音频服务时自动跳过）。测试与依赖细节见 [docs/install-from-source.md](docs/install-from-source.md)，事件协议实现位于 `ds5/event_proto.py`、`ds5/event_server.py`、`ds5/event_synth.py`、`ds5/haptic_mixer.py`。
