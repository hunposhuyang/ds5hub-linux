# DualSense Linux

DualSense Linux 是面向 Linux 桌面的 DualSense / DualSense Edge 控制面板与工具集，基于 Python + GTK4/libadwaita，集成蓝牙桥接、系统音频触觉、手柄扬声器控制、麦克风降噪与系统托盘。当前版本：`0.1.0`。

## 快速开始（AppImage，推荐）

1. 从 Releases 下载 `DualSense-Linux-0.1.0-x86_64.AppImage`（aarch64 为 `DualSense-Linux-0.1.0-aarch64.AppImage`）。
2. 添加执行权限：`chmod +x DualSense-Linux-0.1.0-x86_64.AppImage`
3. 直接运行：`./DualSense-Linux-0.1.0-x86_64.AppImage`

首次以真实 AppImage 运行时（`APPIMAGE` 环境变量非空；tar.gz 安装或直接运行 `build/AppDir/AppRun` 不会触发）会自动写入用户级桌面入口与图标（`~/.local/share/applications`、`~/.local/share/icons/hicolor`）。若检测到系统权限尚未配置，会弹出一次授权引导，点击“立即配置”即可通过 pkexec/sudo 执行内置 `setup_root.sh`，无需手动解包 AppImage。

```sh
./DualSense-Linux-0.1.0-x86_64.AppImage --version          # 显示版本
./DualSense-Linux-0.1.0-x86_64.AppImage --check            # 宿主环境检测报告与当前发行版修复命令
./DualSense-Linux-0.1.0-x86_64.AppImage --setup-root       # 手动配置系统权限
./DualSense-Linux-0.1.0-x86_64.AppImage --uninstall-system # 移除系统级配置
```

AppImage 已捆绑 Python、GTK4/libadwaita、PyGObject、numpy/scipy、libasound、libopus，以及 Pulse 协议主路径所需的 `pactl`/`parec`/`pacat` 客户端工具和库；构建机可用时还会捆绑 `pw-cli`/`pw-dump`/`pw-cat` 与 PipeWire 客户端模块/SPA 插件/配置（`usr/lib/pipewire-0.3`、`usr/lib/spa-0.2`、`usr/share/pipewire`，用于纯 PipeWire 原生降级）。wrapper 自定位并重新导出 `LD_LIBRARY_PATH`，在目录存在时导出 PipeWire 目录变量；缺少 `pactl`/`parec`/`pacat` 时构建失败。仍依赖宿主提供内核模块（`vhci-hcd`/`hid_playstation`/`hid_generic`/`snd-usb-audio`）、udev/logind、音频服务（PulseAudio 或 PipeWire/pipewire-pulse，纯 ALSA 自动降级）、BlueZ、显示服务器、GPU 驱动与 glibc。缺失项可用 `--check` 查看，并按报告给出的当前发行版命令安装。

发布用 AppImage 使用固定静态链接的 `type2-runtime`（20251108），不依赖宿主 `libfuse2`，下载后 `chmod +x` 直接运行即可。若极老内核或特殊环境无法挂载，可使用 `./DualSense-Linux-0.1.0-x86_64.AppImage --appimage-extract-and-run`，或改用下方 tar.gz。

## 备选：tar.gz + install.sh

从 Releases 下载 `DualSense-Linux-0.1.0-x86_64.tar.gz`（不依赖 FUSE），解压后在版本化目录中运行 `./install.sh`：

```sh
tar -xzf DualSense-Linux-0.1.0-x86_64.tar.gz
cd DualSense-Linux-0.1.0-x86_64
./install.sh
```

`install.sh` 会自动完成用户级安装（应用目录、`~/.local/bin/dualsense-linux` 启动器、桌面文件与图标），并通过 sudo/pkexec 执行 `setup_root.sh`；它读取 build-info 中的 `ARCH` 与 `VERSION`，校验包架构与当前系统一致并显示版本。请以普通用户运行安装/卸载：以 root 运行安装/卸载会被拒绝，只有 `--setup-root` 允许 root 直接执行。常用选项：

```sh
./install.sh --no-root       # 仅安装用户级文件，跳过 root 初始化
./install.sh --setup-root    # 只执行 root 初始化（优先使用当前发行目录的脚本）
./install.sh --uninstall     # 卸载用户级文件，并尝试移除 root 系统配置
```

安装后应用目录不保留 `install.sh`，卸载时请在保留的发行目录中运行 `./install.sh --uninstall`；如果发行目录已删除，可用 `sudo sh ~/.local/share/dualsense-linux/app/usr/share/dualsense-linux/tools/setup_root.sh --uninstall` 移除系统级配置，再按需清理用户目录中的应用目录、启动器、桌面文件与图标。安装后运行 `dualsense-linux` 或从桌面菜单启动（若 `~/.local/bin` 不在 `PATH`，请从菜单启动或将其加入 `PATH`）。`setup_root.sh` 的行为见 [docs/building.md](docs/building.md)。

## 源码一键安装

在完整源码仓库根目录运行：

```sh
tools/install-source.sh
```

脚本先用 `ds5.envcheck --mode source` 检测本机依赖并打印逐项报告与当前发行版的精确安装命令（不会自动安装系统包）。必需项全部满足后才安装用户级启动器 `~/.local/bin/dualsense-linux`、桌面文件与图标（不复制源码），随后调用 `tools/setup_root.sh`；有任何必需项缺失会明确退出且不安装。选项：`--check`（只检测）、`--no-root`、`--setup-root`、`--uninstall`、`--help`。

也可按发行版手动安装依赖后运行 `./ds5ui`、`./ds5ctl devices`、`./ds5ctl status`，并执行 `sudo tools/setup_root.sh`（安装 udev 规则、权限 helper、严格 HID 驱动 helper 与 sudoers，并加载 `hid_generic` 等模块）；`ds5ctl --version` 输出 `ds5ctl 0.1.0`（`--version`/`-h`/`--help`/`devices` 在缺少 numpy/scipy 时也可运行，`status` 等命令缺失依赖时会输出环境检查报告），界面“总览”页显示版本与致谢。详细包命令、虚拟环境、解释器选择与手工桌面集成见 [docs/install-from-source.md](docs/install-from-source.md)。

## 构建与发布

- 本地构建：`tools/build_appimage.sh`（`--appdir-only` 只构建并验证 `build/AppDir`）、`tools/build_tarball.sh`；产物为版本化文件 `build/DualSense-Linux-<version>-<arch>.AppImage` 与 `.tar.gz`，版本默认取自 `VERSION`（当前 `0.1.0`），可用 `VERSION` 环境变量覆盖。
- 发布构建：`tools/build_release.sh --tag v0.1.0`，需在 Ubuntu 22.04 环境（glibc 2.35 基线）运行，强制 `DS5_ENFORCE_BASELINE=1` 检查，生成 AppImage、tar.gz 与 `build/SHA256SUMS`；不会自动下载或安装工具。
- 发布步骤：更新 `VERSION`（当前 `0.1.0`）→ 提交 → `git tag v0.1.0` → `git push origin dev master --tags`（保留 `dev` 与 `master` 分支）。推送 `v*` tag 会触发 `.github/workflows/release.yml` 校验 `v${VERSION}`、下载 appimagetool、构建并上传 AppImage/tar.gz/SHA256SUMS 到 GitHub Release。
- 详细构建依赖、Ubuntu 22.04 容器/VM 基线、glibc 检查、CI 与发布流程见 [docs/building.md](docs/building.md)。

## 功能与兼容性

- **蓝牙 → 虚拟 USB 桥接**：将蓝牙手柄经 USB/IP 暴露为虚拟 USB 复合设备，由内核 `hid-playstation` 与 `snd-usb-audio` 接管；启动时经严格 root helper 将物理蓝牙手柄临时切到 hid-generic、等待并隐藏/独占其原始输入节点，停止时恢复 playstation 绑定；可开关自动桥接（`bridge_auto`）。
- **系统音频触觉与事件触觉**：捕获系统默认输出的播放声音经 numpy/scipy DSP 合成为握把振动（四声道监听显式映射，仅前声道进入 DSP；尊重 sink 音量/静音，避免默认输出被强制切换或上混叠加），并提供本地 loopback JSONL 事件协议，见 [docs/event-protocol.md](docs/event-protocol.md)。
- **手柄扬声器、麦克风降噪与桌面集成**：控制扬声器输出/音量/前置增益；麦克风支持高通、频谱降噪、噪声门与可选 RNNoise，可创建虚拟降噪麦克风 `ds5-mic-dn`（Pulse 协议下用 `pactl module-null-sink`，纯 PipeWire 原生回退用 `pw-cli`）；提供 GTK4 控制面板与可选 StatusNotifier 托盘（`minimize_to_tray` 默认关闭）。
- **DualSense Edge 基础支持**：识别 PID `0x0df2`，解析额外按键 `fn1`/`fn2`/`paddle_left`/`paddle_right`；蓝牙桥接仍虚拟为标准 DualSense，不提供 Edge Profile/扳机死区配置。
- 兼容基线为 Ubuntu 22.04（Python 3.10、GTK 4.6、libadwaita 1.1、PipeWire 0.3.48 等）；X11/Wayland 均可运行。音频后端自动探测：Pulse 协议主路径（`pactl`/`parec`/`pacat`）同时覆盖 PulseAudio 与 `pipewire-pulse`（Ubuntu 22.04 两种桌面音频栈均适用）；纯 PipeWire 无 `pipewire-pulse` 时走原生 `pw-cli`/`pw-dump`/`pw-cat` 降级（系统监听暂不可用）；纯 ALSA 下事件触觉、HID 与蓝牙桥接仍可用，系统监听/虚拟麦克风标注不可用。监听失败不会关闭输出或停止事件触觉固定时钟。系统托盘依赖桌面提供 `StatusNotifierWatcher`（GNOME 需 AppIndicator 扩展等），不可用时优雅降级。Flatpak 不适合本应用；WSL2/容器未验证。详见 [docs/compatibility.md](docs/compatibility.md)。

## 文档索引

- [docs/compatibility.md](docs/compatibility.md)：系统要求、捆绑内容与宿主依赖、Ubuntu 22.04 基线、音频栈与降级矩阵、Wayland/X11/托盘、内核与 Edge、glibc、AppImage runtime 与沙箱限制。
- [docs/install-from-source.md](docs/install-from-source.md)：源码一键安装脚本、手动依赖与虚拟环境、解释器选择、源码运行、桌面文件/图标、测试。
- [docs/building.md](docs/building.md)：AppImage/tar.gz 构建、glibc 基线与 Ubuntu 22.04 构建、发布脚本、CI/Release、安装脚本布局与 `setup_root.sh`。
- [docs/event-protocol.md](docs/event-protocol.md)：本地事件触觉协议（loopback JSONL、事件/变体/强度/声像、layer 租约、客户端示例）。

## 开发与测试

运行单元测试：`.venv/bin/python -m unittest discover -s tests`（或激活虚拟环境后 `python -m unittest discover -s tests`；部分集成测试在没有手柄或音频服务时自动跳过）。测试与依赖细节见 [docs/install-from-source.md](docs/install-from-source.md)，事件协议实现位于 `ds5/event_proto.py`、`ds5/event_server.py`、`ds5/event_synth.py`、`ds5/haptic_mixer.py`。

## 许可

本项目源码采用 MIT 许可证，见 [LICENSE](LICENSE)。AppImage 等发布产物可能捆绑的第三方组件及其许可证义务见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)；其中 PS5Haptics 的 MIT 许可证全文见 [LICENSES/PS5Haptics-MIT.txt](LICENSES/PS5Haptics-MIT.txt)。发布包（AppImage 与 tar.gz）也会将 `LICENSE`、`README.md`、`THIRD_PARTY_NOTICES.md` 与 `LICENSES/` 随附在 `usr/share/doc/dualsense-linux/`。

本项目与 Sony Interactive Entertainment 无关联，未获其认可或授权；“DualSense”等名称仅用于说明兼容设备。

## 致谢

- [PS5Haptics](https://github.com/QINYAN123/PS5Haptics)：Copyright (c) 2026 轻言black (GitHub: QINYAN123)，MIT 许可。`ds5/dsp.py` 派生自其 `haptic_dsp.py`，感谢其音频触觉 DSP 工作。
- [DS5-USBIP](https://github.com/rhoquinn8217/DS5-USBIP)：Copyright (C) 2026 Ciprian Teodor Misaila，fork additions Copyright (C) 2026 rhoquinn8217，GPL-3.0-or-later。本项目仅参考其协议、参数与思路（如 `0x36` 音频流、45 kHz reservoir、Opus 参数、USB/IP 与 DualSense 描述符等），未复制源代码。
