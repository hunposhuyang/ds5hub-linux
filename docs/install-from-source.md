# 从源码安装与运行

以下包名供常见发行版参考；具体包名可能随发行版版本变化，请以本地软件源为准。只需要运行图形界面/CLI 时安装依赖即可，不需要安装编译工具链。

## Arch Linux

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
- numpy/scipy 可通过 `python-numpy python-scipy` 安装，或按下方“虚拟环境”通过 pip 安装。
- 直接 ALSA 路径还需要系统的 `libasound.so.2`（alsa-lib）。

## Ubuntu 22.04 / Debian

```sh
sudo apt update
sudo apt install python3 python3-venv python3-pip python3-gi python3-gi-cairo \
    gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-gdkpixbuf-2.0 \
    libgtk-4-1 libadwaita-1-0 librsvg2-2 librsvg2-common \
    libgdk-pixbuf-2.0-0 libglib2.0-bin gsettings-desktop-schemas bluez \
    pipewire pipewire-pulse pipewire-bin pulseaudio-utils \
    libasound2 libopus0
```

说明：

- 需确保有会话管理器，例如 Ubuntu 22.04 常见的 `pipewire-media-session`，或安装 `wireplumber`。
- `pactl`/`parec`/`pacat` 由 `pulseaudio-utils` 提供；`pw-cli`/`pw-dump`/`pw-cat` 通常由 `pipewire-bin` 提供。
- `libopus0` 提供 `libopus.so.0`；如软件源提供 `librnnoise0` 可额外安装以启用 RNNoise，否则 RNNoise 自动不可用。
- numpy/scipy 可安装 `python3-numpy python3-scipy`（22.04 为 numpy 1.21.5 / scipy 1.8.0），或按下方虚拟环境通过 pip 安装。
- `libasound2` 提供直接 ALSA 路径使用的 `libasound.so.2`。

## Fedora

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
   - `ds5ctl` 只要求能导入 `numpy` 与 `scipy`（可直接导入，或在匹配版本的 `.venv/lib/pythonX.Y/site-packages` / `.venv/lib64/...` 中导入）；
3. 如果以上候选都不满足导入条件，则回退到上述顺序中第一个存在的可执行文件（之后运行时可能因缺少模块失败）。

选中解释器后，脚本会把仓库根目录加入 `PYTHONPATH`；若存在与所选解释器 Python 版本匹配的 `.venv/lib/pythonX.Y/site-packages` 或 `.venv/lib64/pythonX.Y/site-packages`，也会一并加入。`ds5ui` 还会把仓库的 `data/` 加入 `XDG_DATA_DIRS`。两个脚本都会先切换到仓库根目录再执行（`python -m ui.app` / `python -m ds5.cli`），因此可以从任意目录调用。

示例：

```sh
./ds5ui
./ds5ctl devices
./ds5ctl status
DS5_PYTHON=/usr/bin/python3 ./ds5ui
```

首次使用前需运行 root 初始化（加载 `vhci-hcd`/`hid_playstation`、安装 udev 规则与 vhci 权限配置）：

```sh
sudo tools/setup_root.sh
```

说明见 [building.md](building.md)。配置保存在 `~/.config/dualsense-linux/config.json`（遵循 `XDG_CONFIG_HOME`）。若需要系统级安装与桌面集成，可直接使用发行 tarball 中的 `install.sh`，见 [building.md](building.md)。

## 桌面文件与图标手工安装（源码或 AppImage 解包）

源码运行时，可手动复制桌面文件与图标，使应用出现在桌面菜单中：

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

AppImage 解包后（`./DualSense-Linux-<arch>.AppImage --appimage-extract`）也包含 `squashfs-root/dev.hpsy.DualSense.desktop` 与 `squashfs-root/usr/share/icons/hicolor/`；可按同样方式复制，并把 `.desktop` 的 `Exec=` 改为 AppImage 或 `squashfs-root/AppRun` 的绝对路径。也可以直接使用 tarball 附带的 `install.sh`，它会自动生成指向已安装 `AppRun` 的启动器与桌面文件。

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
