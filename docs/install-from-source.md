# 从源码安装与运行

本文说明源码一键安装脚本、手动安装发行版依赖、运行与测试。包名供常见发行版参考，具体可能随版本变化，请以本地软件源与环境检测报告为准。只需要运行图形界面/CLI 时安装依赖即可，不需要安装编译工具链。AppImage / tar.gz 通常已捆绑用户态依赖，见 [compatibility.md](compatibility.md)。

## 源码一键安装（推荐）

在完整源码仓库根目录运行 `tools/install-source.sh`：

```sh
tools/install-source.sh [--check | --setup-root | --uninstall] [--no-root] [--help]
```

脚本行为：

- 先用 `ds5.envcheck --mode source` 检测本机依赖，并打印逐项报告与当前发行版的精确安装命令；脚本**不会自动安装任何系统包**。
- 必需项全部满足后，安装用户级启动器 `${XDG_BIN_HOME:-$HOME/.local/bin}/dualsense-linux`、桌面文件 `${XDG_DATA_HOME:-$HOME/.local/share}/applications/dev.hpsy.DualSense.desktop` 与图标，不复制源码；随后调用 `tools/setup_root.sh` 完成 root 初始化。任一必需项缺失时会打印提示、明确退出且不安装（退出码非零）。
- 启动器指向当前仓库的 `ds5ui`，因此不要移动或删除源码目录；`--uninstall` 不会删除源码目录与用户配置。
- 安装/卸载请以普通用户运行：以 root 运行安装/卸载会被拒绝；`--setup-root` 允许 root 直接执行（普通用户执行 `--setup-root` 时脚本会通过 sudo/pkexec 提权），`--check` 仅检测。
- 环境变量：`DS5_PYTHON` 指定检测与启动使用的 Python 3（默认依次尝试 `/usr/bin/python3` 与 `PATH` 中的 `python3`；需 Python 3.10+，由 envcheck 检查）；`XDG_BIN_HOME`、`XDG_DATA_HOME` 可修改用户级安装位置。

选项：

| 选项 | 说明 |
| --- | --- |
| （无选项） | 检测本机依赖；全部必需项满足后安装用户级启动器、桌面文件与图标，然后尝试执行 root 级初始化 |
| `--check` | 只运行环境检测，不安装；必需项全部满足返回 0，否则返回非 0 |
| `--no-root` | 安装/卸载时跳过 root 级初始化，并打印稍后执行的命令 |
| `--setup-root` | 只执行 root 级初始化（调用仓库 `tools/setup_root.sh`，通过 sudo/pkexec）；不能与 `--check`、`--no-root` 或 `--uninstall` 同时使用 |
| `--uninstall` | 移除用户级启动器、桌面文件与图标，并尝试移除 root 级系统配置；不删除源码目录与用户配置 |
| `-h`, `--help` | 显示帮助 |

示例：

```sh
tools/install-source.sh --check       # 只检测
tools/install-source.sh               # 检测通过后安装并执行 root 初始化
tools/install-source.sh --no-root     # 安装但跳过 root 初始化
tools/install-source.sh --setup-root  # 只执行 root 初始化
tools/install-source.sh --uninstall   # 卸载用户级文件并尝试移除系统配置
```

安装后运行 `dualsense-linux` 或从桌面菜单启动（若 `~/.local/bin` 不在 `PATH`，请从菜单启动或将其加入 `PATH`）。

## 手动安装发行版依赖

也可以不用一键脚本，手动按发行版安装依赖。`tools/install-source.sh --check` 或在仓库根目录运行 `python3 -m ds5.envcheck --mode source` 会针对当前发行版（Debian/Ubuntu、Fedora、Arch、SUSE 家族）输出逐项报告、缺失项与精确安装命令；环境检测不会自动安装任何软件。

### Arch Linux

```sh
sudo pacman -S --needed python python-gobject gtk4 libadwaita librsvg \
    gdk-pixbuf2 glib2 gsettings-desktop-schemas bluez \
    pipewire pipewire-pulse wireplumber pipewire-audio libpulse \
    opus rnnoise alsa-lib
```

说明：

- `pw-cat` 由 `pipewire-audio` 提供，`pw-cli`/`pw-dump` 由 `pipewire` 提供，`pactl`/`parec`/`pacat` 由 `libpulse` 提供。
- `opus` 提供 `libopus.so.0`（蓝牙桥接 Opus 编解码需要）。
- `rnnoise` 为可选，提供 `librnnoise.so.0`；没有时 RNNoise 自动不可用。
- numpy/scipy 可通过 `python-numpy python-scipy` 安装，或按下方“Python 虚拟环境与解释器选择”通过 pip 安装。
- 直接 ALSA 路径还需要系统的 `libasound.so.2`（`alsa-lib`）。

### Ubuntu 22.04 / Debian

```sh
sudo apt update
sudo apt install python3 python3-venv python3-pip python3-gi python3-gi-cairo \
    gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-gdkpixbuf-2.0 \
    libgtk-4-1 libadwaita-1-0 librsvg2-2 librsvg2-common \
    libgdk-pixbuf-2.0-0 libglib2.0-bin gsettings-desktop-schemas bluez \
    pulseaudio-utils libasound2 libopus0
```

说明：

- 以上命令安装 Pulse 协议工具（`pulseaudio-utils` 提供 `pactl`/`parec`/`pacat`），在 Ubuntu 22.04 上无论音频服务是 PulseAudio 还是已启用的 `pipewire-pulse` 都可直接覆盖完整音频功能。若桌面尚未启用 PipeWire 音频，可额外安装 `pipewire pipewire-pulse pipewire-bin` 并启用 `pipewire-pulse` 与会话管理器（`pipewire-media-session` 或 `wireplumber`）；若已运行 `pipewire-pulse`，走同一 Pulse 协议主路径，纯 PipeWire 无 `pipewire-pulse` 时才走原生降级。
- `libopus0` 提供 `libopus.so.0`；如软件源提供 `librnnoise0` 可额外安装以启用 RNNoise，否则 RNNoise 自动不可用。
- numpy/scipy 可安装 `python3-numpy python3-scipy`（22.04 为 numpy 1.21.5 / scipy 1.8.0），或按下方虚拟环境通过 pip 安装。
- `libasound2` 提供直接 ALSA 路径使用的 `libasound.so.2`。

### Fedora

```sh
sudo dnf install python3 python3-pip python3-gobject gtk4 libadwaita \
    librsvg2 gdk-pixbuf2 glib2 gsettings-desktop-schemas bluez \
    pipewire wireplumber pipewire-utils pulseaudio-utils opus alsa-lib
```

说明：

- `opus` 提供 `libopus.so.0`；如软件源提供 `rnnoise`/`librnnoise` 可额外安装。
- `pactl`/`parec`/`pacat` 由 `pulseaudio-utils` 提供；`pw-cli`/`pw-dump`/`pw-cat` 由 `pipewire`/`pipewire-utils` 提供。
- 若 GTK4/libadwaita 的 typelib 被拆分为单独包，请安装对应的 GIR/typelib 运行时包（例如 GdkPixbuf typelib）。
- numpy/scipy 可通过 `python3-numpy python3-scipy` 或虚拟环境安装。
- 直接 ALSA 路径需要 `alsa-lib` 提供的 `libasound.so.2`。

openSUSE 等其他发行版可直接运行 `tools/install-source.sh --check`，按环境检测报告给出的当前发行版包命令安装。

## Python 虚拟环境与解释器选择

`ds5/dsp.py` 等音频 DSP 功能以及测试需要 `numpy` 和 `scipy`（不使用 `onnxruntime`）。可使用系统包，也可在仓库根目录创建虚拟环境：

```sh
python3 -m venv .venv
.venv/bin/pip install numpy scipy
```

`ds5ui` 与 `ds5ctl` 的启动脚本不强制使用 `.venv`，也不硬编码 Python 版本。解释器选择顺序如下：

1. 若设置了 `DS5_PYTHON`，直接使用它，不再探测；
2. 否则依次尝试 `/usr/bin/python3`、`PATH` 中的 `python3`、仓库内 `.venv/bin/python`，选择第一个可用的解释器：
   - `ds5ui` 要求能 `import gi`，并且能导入 `numpy` 与 `scipy`（可直接导入，或在匹配 Python 版本的 `.venv/lib/pythonX.Y/site-packages` / `.venv/lib64/pythonX.Y/site-packages` 中导入）；
   - `ds5ctl` 选择解释器时优先能导入 `numpy` 与 `scipy` 的候选（可直接导入，或在匹配版本的 `.venv/lib/pythonX.Y/site-packages` / `.venv/lib64/...` 中导入），但 `--version`、`-h`/`--help` 与 `devices` 子命令只需标准库即可运行；
3. 如果以上候选都不满足导入条件，则回退到上述顺序中第一个存在的可执行文件；`ds5ctl` 仅在 `status` 等需要 Engine/numpy/scipy 的命令前做严格依赖检查，缺失时打印信息并运行 `python -m ds5.envcheck --mode source` 输出环境检查报告（而不是 Python Traceback），再以非零退出；`ds5ui` 在依赖不完整时同样打印报告并非零退出。若仓库中没有 `ds5/envcheck.py`，启动器会提示运行 `tools/install-source.sh --check`。

选中解释器后，脚本会把仓库根目录加入 `PYTHONPATH`；若存在与所选解释器 Python 版本匹配的 `.venv/lib/pythonX.Y/site-packages` 或 `.venv/lib64/pythonX.Y/site-packages`，也会一并加入。`ds5ui` 还会把仓库的 `data/` 加入 `XDG_DATA_DIRS`。两个脚本都会先切换到仓库根目录再执行（`python -m ui.app` / `python -m ds5.cli`），因此可以从任意目录调用。

示例：

```sh
./ds5ui
./ds5ctl devices
./ds5ctl status
./ds5ctl --version
DS5_PYTHON=/usr/bin/python3 ./ds5ui
```

`ds5ctl --version` 输出 `ds5ctl 0.1.0`；界面“总览”页显示版本与致谢信息。

## 手动运行与 root 初始化

首次使用前需运行 root 初始化（加载 `vhci-hcd`/`hid_playstation`/`hid_generic`、安装 udev 规则、权限 helper 与严格 HID 驱动 helper/sudoers）：

```sh
sudo tools/setup_root.sh
```

说明见 [building.md](building.md)。配置保存在 `~/.config/dualsense-linux/config.json`（遵循 `XDG_CONFIG_HOME`）。若需要系统级安装与桌面集成，可使用 `tools/install-source.sh`（源码）、发行 tarball 的 `install.sh`（见 [building.md](building.md)）或 AppImage（见仓库 [README.md](../README.md)）。

## 桌面文件与图标

`tools/install-source.sh` 与 tar.gz 的 `install.sh` 都会自动安装用户级桌面文件与图标；真实 AppImage 首次运行（`APPIMAGE` 环境变量非空）也会自动写入 `~/.local/share/applications` 与 `~/.local/share/icons/hicolor`，一般无需手工复制。

若手动运行源码并希望添加桌面菜单项，可执行：

```sh
mkdir -p ~/.local/share/applications ~/.local/share/icons/hicolor
cp data/applications/dev.hpsy.DualSense.desktop ~/.local/share/applications/
cp -a data/icons/hicolor/. ~/.local/share/icons/hicolor/
# desktop 文件中的 Exec=ds5ui 依赖 PATH 中的 ds5ui：
# 把仓库根目录加入 PATH，或编辑安装后的 .desktop，将 Exec= 改为 ds5ui 的绝对路径
# 可选刷新缓存（命令不存在或失败可忽略）
update-desktop-database ~/.local/share/applications 2>/dev/null || true
gtk-update-icon-cache -f -t ~/.local/share/icons/hicolor 2>/dev/null || true
```

## 运行单元测试

在仓库根目录执行（示例使用 `.venv`，也可使用系统 Python）：

```sh
.venv/bin/python -m unittest discover -s tests
```

或：

```sh
source .venv/bin/activate
python -m unittest discover -s tests
```

部分涉及真实手柄或 PipeWire/PulseAudio 的集成测试在没有对应硬件/服务时会自动跳过。
