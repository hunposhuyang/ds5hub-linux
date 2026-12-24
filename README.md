# DS5Hub Linux

Linux 下的 DualSense / DualSense Edge 控制面板与工具集：将蓝牙手柄桥接为带音频和麦克风的虚拟 USB 手柄，并提供握把触觉、扬声器/耳机、麦克风降噪控制与环境诊断。包含 GTK4 / libadwaita 图形界面（`ds5ui`）和命令行工具（`ds5ctl`）。

版本变更见 [CHANGELOG.md](CHANGELOG.md)。

## 功能

- **连接与蓝牙桥接**：USB 直连直接访问设备；蓝牙手柄需先在系统中配对，应用默认自动将其经 USB/IP 虚拟为 USB 复合设备（HID + UAC1 声卡），由内核 `hid-playstation` 与 `snd-usb-audio` 接管。自动桥接可在界面关闭。
- **握把触觉**：监听系统默认输出的音频并合成握把振动；另提供本机事件触觉接口（`127.0.0.1:27832`，JSON 行协议，应用运行期间启用），与音频触觉叠加。
- **扬声器 / 耳机**：切换手柄内置扬声器或 3.5 mm 耳机通路，调节音量与前置增益（0–7 硬件档位）。系统输出选为 DualSense 时手柄扬声器发声，选其他输出时静音。
- **麦克风降噪**：高通 → 可选 RNNoise → 频谱降噪 → 噪声门。USB 直连时提供虚拟麦克风 `ds5-mic-dn`；蓝牙桥接时虚拟 USB 麦克风直接输出降噪后的音频。
- **界面与诊断**：总览、触觉、调试、扬声器、麦克风、配置页；检测依赖、驱动与权限并支持一键配置；可选托盘图标（关闭最小化到托盘，默认关闭）。
- **触觉体验**：播放自己的游戏/音乐即可感受系统音频驱动的握把触觉，提供强度增益、低频力度、细节/纹理三个可测调节；另提供合成事件试听（明确标注为合成示意，仅用于调试事件协议，并非真实录音）。
- **DS5 调试中心与摇杆校准**：实时输入测试（摇杆/扳机/按键/触摸板/IMU）、输出状态只读解码、链路遥测、原始报告录制与诊断包导出；USB 有线直连 DualSense / DualSense Edge 支持摇杆中心/外圈校准与 12 项微调（临时生效可撤销、写入保护检查、电量 ≥30% 才可永久保存、校准记录）。

## 环境要求

- Linux（x86_64 / aarch64；当前 Release 发布包为 x86_64）。
- 内核模块：`vhci-hcd`、`hid-playstation`、`hid-generic`、`snd-usb-audio`（蓝牙桥接与音频需要；Debian/Ubuntu 常需安装 `linux-modules-extra-$(uname -r)`）。
- 音频服务：PulseAudio 或 PipeWire（`pipewire-pulse`），用于系统音频监听与虚拟麦克风；纯 ALSA 下自动降级：HID、扬声器硬件控制、事件触觉与蓝牙桥接仍可用，系统监听与虚拟麦克风不可用。
- 蓝牙需要 BlueZ；界面需要 X11 或 Wayland 会话；系统托盘需要桌面支持 StatusNotifierWatcher（GNOME 需 AppIndicator 扩展）。
- 发布包（AppImage / tar.gz）已捆绑 Python、GTK4/libadwaita、PyGObject、numpy/scipy、ALSA/Opus 与 `pactl`/`parec`/`pacat`。源码运行还需 Python 3.10+ 及对应发行版依赖包（Ubuntu/Debian 示例：`sudo apt install python3 python3-gi python3-numpy python3-scipy gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-gdkpixbuf-2.0 libgtk-4-1 libadwaita-1-0 libgdk-pixbuf-2.0-0 libasound2 libopus0 kmod pulseaudio-utils pipewire-bin`），可选 `librnnoise0` 提供 RNNoise 降噪（缺失时自动禁用）。
- 环境检测（AppImage 用 `--check`，源码用 `python3 -m ds5.envcheck` 或 `tools/install-source.sh --check`）会列出缺失项及当前发行版的安装命令。

## 安装与运行

### AppImage（推荐）

从 Releases 下载后添加可执行权限并运行：

```sh
chmod +x DS5Hub-Linux-*-x86_64.AppImage
./DS5Hub-Linux-*-x86_64.AppImage
```

首次运行会写入桌面入口与图标；若尚未配置系统权限会弹出一次授权引导。其他命令：

```sh
./DS5Hub-Linux-*-x86_64.AppImage --check             # 环境检测
./DS5Hub-Linux-*-x86_64.AppImage --setup-root        # 配置系统权限
./DS5Hub-Linux-*-x86_64.AppImage --uninstall-system  # 移除系统权限配置
```

### tar.gz

```sh
tar -xzf DS5Hub-Linux-*-x86_64.tar.gz
cd DS5Hub-Linux-*-x86_64
./install.sh            # 安装到当前用户并配置系统权限
```

`./install.sh` 安装启动器 `~/.local/bin/ds5hub-linux`、桌面文件与图标；`--no-root` 跳过系统权限配置，`--uninstall` 卸载。安装后从桌面菜单或运行 `ds5hub-linux` 启动。

### 源码

```sh
tools/install-source.sh   # 检测依赖、安装启动器/桌面入口（指向源码）并配置系统权限
./ds5ui                   # 不安装直接运行图形界面
./ds5ctl devices          # 列出手柄设备
./ds5ctl status           # 查看连接、电量与音频/触觉/麦克风状态
```

首次使用前需执行一次系统权限初始化：`tools/install.sh` 与 `tools/install-source.sh` 会自动尝试执行，AppImage 首次运行会弹窗引导；也可手动执行 `sudo tools/setup_root.sh`（卸载：`sudo tools/setup_root.sh --uninstall`），或在界面「配置 → 一键配置系统权限」中完成。它会加载内核模块，并安装 udev 规则、权限 helper 与受限 HID 驱动 helper/sudoers。

## 使用要点

- 蓝牙配对由系统蓝牙设置完成，本应用不负责配对。
- 手柄扬声器/耳机跟随系统输出：在系统设置中选择 DualSense 输出后发声，选其他输出时静音；界面「总览 → 切换输出」用于从 DualSense/虚拟麦克风默认输出切回其他输出。握把触觉由当前默认输出正在播放的音频生成。
- 设置保存在 `~/.config/ds5hub-linux/config.json`（遵循 `XDG_CONFIG_HOME`）；从旧版 `dualsense-linux` 升级时会自动复制旧配置，旧启动器、桌面入口、图标与系统权限文件会在安装或重新配置系统权限时清理。
- 摇杆校准与微调仅支持 **USB 有线直连**的原装 DualSense / DualSense Edge（蓝牙与蓝牙桥接虚拟设备不可用）。校准先写入内存临时生效，确认效果后再永久保存；永久保存会覆盖手柄原有校准数据（电量需 ≥30%，写入时不要拔线；DualSense Edge 保存后需拔掉 USB 等 10 秒再连接）。本机校准记录保存在 `~/.config/ds5hub-linux/calibration_history.json`。

## 开发

```sh
xvfb-run -a python3 -m unittest discover -s tests -v   # 单元测试；缺少硬件或服务的用例自动跳过
./.venv/bin/python3 tools/baseline_measure.py --json build/baseline.json  # 离线基线测量
bash tools/build_appimage.sh    # 构建 AppDir 并用 appimagetool 生成 AppImage
bash tools/build_tarball.sh     # 构建 tar.gz（可加 --skip-build）
bash tools/build_release.sh     # 在 Ubuntu 22.04 基线一键构建 AppImage、tar.gz 与 SHA256SUMS
```

构建与发布以 Ubuntu 22.04（glibc 2.35、Python 3.10）为兼容基线；测试需先安装运行依赖。

工程文档：架构决策记录见 [docs/adr/](docs/adr/README.md)，官方级地基对齐的 10 项任务清单见 [docs/roadmap-issues.md](docs/roadmap-issues.md)。

## 许可

本项目源码采用 MIT 许可证，见 [LICENSE](LICENSE)。AppImage 等发布产物可能捆绑的第三方组件及其许可证义务见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)；其中 PS5Haptics 的 MIT 许可证全文见 [LICENSES/PS5Haptics-MIT.txt](LICENSES/PS5Haptics-MIT.txt)，dualshock-tools 的 MIT 许可证全文见 [LICENSES/dualshock-tools-MIT.txt](LICENSES/dualshock-tools-MIT.txt)。发布包（AppImage 与 tar.gz）也会将 `LICENSE`、`README.md`、`CHANGELOG.md`、`THIRD_PARTY_NOTICES.md` 与 `LICENSES/` 随附在 `usr/share/doc/ds5hub-linux/`。

本项目与 Sony Interactive Entertainment 无关联，未获其认可或授权；“DualSense”等名称仅用于说明兼容设备。

## 致谢

- [PS5Haptics](https://github.com/QINYAN123/PS5Haptics)：Copyright (c) 2026 轻言black (GitHub: QINYAN123)，MIT 许可。`ds5/dsp.py` 派生自其 `haptic_dsp.py`，感谢其音频触觉 DSP 工作。
- [DS5-USBIP](https://github.com/rhoquinn8217/DS5-USBIP)：Copyright (C) 2026 Ciprian Teodor Misaila，fork additions Copyright (C) 2026 rhoquinn8217，GPL-3.0-or-later。本项目仅参考其协议、参数与思路（如 `0x36` 音频流、45 kHz reservoir、Opus 参数、USB/IP 与 DualSense 描述符等），未复制源代码。
- [DualShock Calibration GUI / dualshock-tools](https://github.com/dualshock-tools/dualshock-tools.github.io)：Copyright (c) 2024 the_al，MIT 许可；摇杆校准协议、写入保护与微调流程参考该项目及 [GamepadTester.cn](https://www.gamepadtester.cn/ps-controller-calibration/) 的公开实现行为，许可证见 `LICENSES/dualshock-tools-MIT.txt`。

## 路线图

![DS5Hub Linux 路线图](assets/roadmap.png)

> **下一站，更懂 DualSense。** 从“能用”到“好用”，再到为每款游戏量身定制——这是 DS5Hub Linux 接下来的方向。

### 长期方向

- 🎮 **DS5 调试支持升级**：让每一次连接、每一个按键与传感器都清晰可见。持续扩展 DualSense / DualSense Edge 的状态诊断与调试能力，覆盖更多灯效、传感器与异常场景，排障不再靠猜。
- 🔊 **音频震动体验革新**：不止是“会震”，而是“震得对”。打磨更低的触觉延迟、更跟手的响应曲线与更宽动态范围，让枪声、脚步与引擎轰鸣都化作掌心真实的触感。
- 🎯 **单游戏专属震动适配**：同一套震动，不该套用于所有游戏。为单款游戏提供第三方音频震动适配与专属配置，自动补偿输出与混音差异，开箱即得恰到好处的反馈。

### 官方级地基对齐（10 项）

> 内容可以后期补齐，但底层骨架先与官方对齐；按 P0 → P1 → P2 推进。

**P0 · 体验上限地基**

1. **全带宽触觉波形直通**：任意 48 kHz PCM 波形/素材直达手柄；DSP 只是触觉生成器之一，而不是唯一通道。
2. **高品质蓝牙降采样链**：抗混叠 FIR + 高质量 48 kHz→3 kHz 重采样 + dither/噪声整形（3 kHz S8 输出）。
3. **低延迟与缓冲工程**：缩小控制器缓冲深度与主机侧队列，建立并验证端到端延迟预算。
4. **统一输出调度器**：共享样本时钟、事件时间戳与来源优先级仲裁（原生波形 / 音频 DSP / 事件层 / 扬声器）。

**P1 · 体验还原骨架**

5. **触觉素材播放引擎**：采样波形、循环、淡入淡出、优先级与语音池。
6. **执行器响应校准**：左右音圈频响、灵敏度、极性与 DualSense Edge 差异补偿。
7. **低延迟采集与接入**：PipeWire / 引擎侧接入，替代长窗回采路径。
8. **扬声器 × 触觉同步**：样本级对齐与扬声器/触觉统一混音总线。

**P2 · 官方功能完整度**

9. **自适应扳机与灯效引擎**：效果编排，以及与内核 FF/驱动的输出所有权仲裁。
10. **多手柄与能力模型**：多实例会话、设备能力描述与通道映射。

具体顺序与范围可能随反馈调整，欢迎在 [Issues](https://github.com/hunposhuyang/ds5hub-linux/issues) 中交流你的想法与需求。
