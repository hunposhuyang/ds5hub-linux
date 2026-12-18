# 构建、安装与 root 初始化

本文说明 AppImage / tar.gz 的构建方式、发布脚本与 CI、`tools/install.sh` 的安装布局，以及 `tools/setup_root.sh` 的系统级行为。构建脚本只使用本机已安装的工具与库，**不会自动下载或安装任何依赖**；缺少必要条件时会打印提示并以非零退出。当前版本见仓库根目录 `VERSION`（`0.1.0`）。

## AppImage 构建

脚本：`tools/build_appimage.sh`

```sh
# 只生成并验证自包含的 build/AppDir（不需要 appimagetool；含运行时自检与基线扫描）
tools/build_appimage.sh --appdir-only

# 生成 build/AppDir 并调用 appimagetool 生成版本化 AppImage
tools/build_appimage.sh

# 指定输出路径
tools/build_appimage.sh /path/to/DualSense-Linux-0.1.0-x86_64.AppImage

# 指定 PATH 之外的 appimagetool 与固定静态 AppImage runtime
APPIMAGETOOL=/path/to/appimagetool \
APPIMAGE_RUNTIME=/path/to/runtime-x86_64 tools/build_appimage.sh

# 指定构建 Python（默认 /usr/bin/python3）
PYTHON=/usr/bin/python3 tools/build_appimage.sh --appdir-only

# 覆盖版本（默认读取仓库根目录 VERSION）
VERSION=0.1.0 tools/build_appimage.sh --appdir-only

# 发布模式：强制 glibc 符号版本不超过 2.35（Ubuntu 22.04 基线）
tools/build_appimage.sh --release
DS5_ENFORCE_BASELINE=1 tools/build_appimage.sh --appdir-only
```

- 默认输出：`build/DualSense-Linux-<version>-<arch>.AppImage`；`<version>` 默认取自根目录 `VERSION`（当前 `0.1.0`），可用 `VERSION` 环境变量覆盖；`<arch>` 由 `uname -m` 映射为 `x86_64` 或 `aarch64`，仅支持这两种架构，不做交叉编译。
- `--appdir-only`：只生成并验证 `build/AppDir`（含运行时自检与 glibc 基线扫描），不调用 `appimagetool`；可直接运行 `build/AppDir/AppRun`。
- `--release`：等价于 `DS5_ENFORCE_BASELINE=1`，强制 glibc 符号版本 ≤ 2.35（Ubuntu 22.04 基线）。
- 环境变量：`VERSION`、`APPIMAGETOOL`（默认 `appimagetool`）、`PYTHON`（默认 `/usr/bin/python3`）、`DS5_ENFORCE_BASELINE`（设为 `1` 时 glibc 超基线即失败；普通本地构建仅警告）。
- 生成 AppDir 后执行多项自检：运行时导入自检（确认 `gi`、`Gtk`/`Adw`/`GdkPixbuf`、`numpy`、`scipy`、`ui.app`/`ui.tray`、`ds5.rnnoise` 从 AppDir 加载；按 AppRun 相同方式渲染 AppDir 的 `loaders.cache` 并设置 `GDK_PIXBUF_MODULE_FILE`，验证 GdkPixbuf 支持 `png`、能加载根目录 PNG 图标，且 cache 中的 LoaderDir/loader `.so` 均指向 AppDir 内并存在；无外部 loaders 时验证内置 PNG 加载器）；必需共享库 `libasound.so.2` 与 `libopus.so.0` 存在且可加载；Pulse 主路径必需的 `pactl`/`parec`/`pacat` wrapper 语法与导出变量检查；若存在打包的 PipeWire 模块/SPA 目录，检查关键文件（`libpipewire-module-protocol-native.so`、`libspa-support.so`）并在清空宿主环境后验证 `pw-dump --version`/`pw-cli --version`（缺失时仅警告，不阻断）；打包了 `librnnoise` 或音频工具时验证可加载/`ldd` 无缺失；`AppRun --version` 输出匹配；`AppRun --check` 可执行；ELF 的 glibc 符号版本不超过基线（普通模式超基线警告，发布模式失败；缺少 `readelf` 时普通模式警告跳过、发布模式失败）。
- 发布构建需在 Ubuntu 22.04 容器/VM/CI 中进行；在较新 glibc 的发行版（如新版 Arch）上本地构建通常只能得到高于 2.35 的产物，只能用于本机测试。

### 构建机依赖

`build_appimage.sh` 的检查项与提示对应的依赖：

| 依赖 | 用途/检查 | 备注 |
| --- | --- | --- |
| 基础命令 | `cp mkdir rm ln tar find sed readlink uname dirname basename chmod du grep sort tail head awk mktemp ldd` | 缺少则退出 |
| `readelf`（binutils） | glibc 符号版本基线扫描 | 普通构建缺失警告跳过；`--release`/`DS5_ENFORCE_BASELINE=1` 缺失则失败 |
| Python 3 | 完整标准库（含 `os.py`）与 `sysconfig`；默认 `/usr/bin/python3`，可用 `PYTHON` 覆盖 | 会查询所选 Python 及 `/usr/bin/python3`、`.venv/bin/python` 的 `major.minor`，只使用相同版本的 site-packages |
| PyGObject（`gi`） | 打包进 AppDir 的 `site-packages` | 可从系统或 `.venv`（同 Python 版本）查找 |
| numpy、scipy | 打包进 AppDir 的 `site-packages`（含 `numpy.libs`/`scipy.libs` 若存在） | 优先使用 `.venv`，其次系统；可从 pip 或发行版包安装 |
| `libgtk-4.so.1`、`libadwaita-1.so.0`、`libgdk_pixbuf-2.0.so.0` | 必需共享库，打包进 AppDir | 缺失则退出 |
| `libasound.so.2` | 直接 ALSA 路径；自包含构建必需，打包到 `usr/lib/` | 缺失则退出并给包名提示（`alsa-lib`/`libasound2`） |
| `libopus.so.0`/`.so` | 蓝牙桥接 Opus；自包含构建必需，打包到 `usr/lib/` | 缺失则退出并给包名提示（`opus`/`libopus0`） |
| `librnnoise.so.0`/`.so` | RNNoise 降噪（可选） | 缺失只警告；打包时按 SONAME 复制，宿主也可提供 |
| GI typelibs | 需要 `Gtk-4.0`、`Adw-1`、`GdkPixbuf-2.0`、`GLib-2.0`、`Gio-2.0`、`GObject-2.0` | 缺失则退出 |
| GSettings schemas 目录 | 复制并重新编译到 AppDir | 缺失则退出 |
| `gdk-pixbuf-query-loaders` | 构建机存在外部 gdk-pixbuf loaders 目录时必需，用于生成 `loaders.cache` | 不存在可用 `GDK_PIXBUF_QUERY_LOADERS` 指定；无外部 loaders 时生成占位 cache |
| `glib-compile-schemas` | 重新编译 schemas | 缺失只警告，保留复制的 `gschemas.compiled` |
| `librsvg-2.so.2` | SVG 图标支持 | 缺失只警告，不打包 librsvg |
| PipeWire 模块/SPA 插件/配置目录：`pipewire-0.3`、`spa-0.2`、`/usr/share/pipewire` | 存在时复制到 AppDir 的 `usr/lib/pipewire-0.3`、`usr/lib/spa-0.2`、`usr/share/pipewire`，并将其中 `.so` 加入共享库闭包；供可选的原生 `pw-cli`/`pw-dump`/`pw-cat` 降级路径使用 | 缺少模块或 SPA 目录仅警告（Pulse 主路径不依赖它们）；`/usr/share/pipewire` 不存在仅警告 |
| 音频命令行工具：`pactl`、`parec`、`pacat`（必需集合）与 `pw-cli`、`pw-dump`、`pw-cat`（可选原生集合） | 复制到 `usr/libexec/dualsense-linux/audio-tools/`，并在 `usr/bin/` 生成自定位 wrapper（导出 `LD_LIBRARY_PATH`，并在对应目录存在时导出 `PIPEWIRE_MODULE_DIR`、`SPA_PLUGIN_DIR`、`PIPEWIRE_CONFIG_DIR`） | Pulse 必需集合缺失则退出并给出包名提示；`pw-cli`/`pw-dump`/`pw-cat` 缺失仅警告（仅影响纯 PipeWire 原生路径） |
| `appimagetool` | 生成 AppImage；`--appdir-only` 不需要 | 脚本不会下载：Arch 可从 AUR 安装（如 `paru -S appimagetool`），或从 AppImageKit Releases 下载后 `chmod +x` 并用 `APPIMAGETOOL` 指定 |
| `mksquashfs`（`squashfs-tools`） | `appimagetool` 打包 AppImage 时使用 | 脚本自身不直接检查，但打包 AppImage 需要 |
| `pkg-config` | 可选：辅助查找库、typelib、loaders 目录 | 不可用时回退常见路径 |

参考安装命令（包名随发行版版本可能变化）：

Arch Linux：

```sh
sudo pacman -S --needed python python-gobject gtk4 libadwaita gdk-pixbuf2 \
    librsvg glib2 gsettings-desktop-schemas alsa-lib opus rnnoise \
    libpulse pipewire squashfs-tools binutils
# appimagetool 从 AUR 或 AppImageKit Releases 获取
# numpy/scipy 可通过 python-numpy python-scipy 或 .venv pip 安装
# pw-cat 由 pipewire-audio 提供（可选回退）
```

Ubuntu 22.04：

```sh
sudo apt update
sudo apt install python3 python3-venv python3-pip python3-gi \
    gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-gdkpixbuf-2.0 \
    libgtk-4-1 libadwaita-1-0 libgdk-pixbuf-2.0-0 libgdk-pixbuf-2.0-dev \
    librsvg2-2 libglib2.0-bin gsettings-desktop-schemas \
    libasound2 libopus0 pulseaudio-utils pipewire-bin \
    libpipewire-0.3-modules libspa-0.2-modules \
    squashfs-tools binutils
# numpy/scipy 可安装 python3-numpy python3-scipy 或 .venv pip install numpy scipy
# librnnoise0：Ubuntu 22.04 官方源无此包；如软件源提供可额外安装（可选）
# pulseaudio-utils/pipewire-bin 提供打包用音频命令行工具
# appimagetool 需手动从 AppImageKit Releases 下载并 chmod +x
```

Fedora：

```sh
sudo dnf install python3 python3-pip python3-gobject gtk4 libadwaita \
    gdk-pixbuf2 gdk-pixbuf2-devel librsvg2 glib2 gsettings-desktop-schemas \
    alsa-lib opus pulseaudio-utils pipewire pipewire-utils \
    squashfs-tools binutils
# numpy/scipy 可通过 python3-numpy python3-scipy 或 .venv pip 安装
# rnnoise/librnnoise 视仓库提供；appimagetool 需手动下载
```

### 在 Ubuntu 22.04 容器/虚拟机中构建与 glibc 说明

- AppImage 与 tar.gz **不打包 glibc 核心库**（`ld-linux*`、`libc`、`libm` 等），也不打包 GPU/图形驱动库（`libGL*`、`libEGL*`、`libGLX*`、`libGLES*`、`libOpenGL*`、`libglapi*`、`libdrm*`、`libgbm*`、`libvulkan*`、`libnvidia*`、`libcuda*` 等）。内置的 Python、GTK、numpy/scipy 以及打包的 `librnnoise`/`libopus` 等二进制要求宿主 glibc 不低于构建机。
- 要兼容 Ubuntu 22.04 宿主，请在 Ubuntu 22.04 容器或虚拟机中构建（例如挂载/克隆仓库，安装上方构建依赖后运行 `tools/build_appimage.sh` 或 `tools/build_tarball.sh`，或运行 `tools/build_release.sh`）。在滚动发行版（如较新的 Arch，glibc 版本更高）上直接构建的产物通常无法在 22.04 运行；普通本地构建在 glibc 符号版本超过 2.35 时只警告，发布构建用 `DS5_ENFORCE_BASELINE=1` 或 `--release` 强制失败，确保不超过 2.35（Ubuntu 22.04）基线。CI 与 GitHub Release 均在 `ubuntu-22.04` 上运行。
- Ubuntu 22.04 自带 libadwaita 1.1.7，当前 UI 已兼容 libadwaita 1.1，可直接作为构建基线。若使用 `.venv` 安装 numpy/scipy，注意 venv 的 Python 版本需与构建 Python 一致（Ubuntu 22.04 为 Python 3.10），构建脚本只使用相同 `major.minor` 的 site-packages。发布模式下若打包的 Python 不是 3.10 会给出提示（glibc 仍按 2.35 强制检查）。
- 运行生成的 AppImage：GitHub Release 工作流通过 `APPIMAGE_RUNTIME`（`appimagetool --runtime-file`）固定使用静态链接的 `type2-runtime` 20251108（SHA256 `2fca8b443c92510f1483a883f60061ad09b46b978b2631c807cd873a47ec260d`），不依赖宿主 `libfuse2`；本地手动构建可设置 `APPIMAGE_RUNTIME=/path/to/runtime-x86_64` 获得同样效果。未指定 runtime 时由 `appimagetool` 自行获取，可能依赖 `libfuse2`，也可用 `--appimage-extract-and-run` 作为兜底。
- AppImage/tar.gz 已内嵌用户态运行时、Pulse 协议主路径工具 `pactl`/`parec`/`pacat`；可选 PipeWire 原生工具与模块/SPA 插件/配置在构建机存在时打包，缺失仅警告。运行时优先使用 Pulse 协议（PulseAudio 或 `pipewire-pulse`），纯 PipeWire/ALSA 自动降级；仍依赖宿主提供内核模块、udev/logind、音频服务、BlueZ、显示服务器、GPU 驱动与 glibc，详见 [compatibility.md](compatibility.md)。

### AppDir 内容与 AppRun 行为

`build/AppDir` 主要包含：

- `usr/share/dualsense-linux/`：`ds5/`、`ui/`、`data/`（排除缓存、tests、`.mimosa` 等）、`tools/setup_root.sh`、`VERSION` 与 `build-info`（`VERSION`/`ARCH`/`PYTHON`/`PLATLIBDIR`）。
- `usr/bin/pythonX.Y`、`python3`/`python` 符号链接与 `usr/${PLATLIBDIR}/pythonX.Y/`（兼容 `platlibdir` 非 `lib` 的发行版）：选定的 Python 可执行文件、完整标准库（排除 `test`、`idlelib`、`tkinter`、`turtledemo`、`ensurepip`、`lib2to3`、`config-*`、缓存、`_tkinter` 等）以及 `site-packages` 中的 `gi`、`numpy`、`scipy`（含可选 `numpy.libs`/`scipy.libs`）。
- `usr/lib/`：对 Python、扩展模块、GTK4、libadwaita、gdk-pixbuf loaders、librsvg、`libasound`、`libopus`、`librnnoise`、音频工具等执行 `ldd` 得到的共享库闭包（排除上述 glibc 核心库和图形驱动库）；`libasound.so.2` 与 `libopus.so.0` 为必需项，缺失构建失败；`librnnoise` 缺失仅警告，存在时按 SONAME 显式复制；`librnnoise`/`libopus` 供 `ctypes` 动态加载。
- 音频工具与 PipeWire 运行数据：`usr/libexec/dualsense-linux/audio-tools/<tool>` 为复制的二进制，`usr/bin/<tool>` 为 POSIX shell wrapper。wrapper 通过 `readlink -f "$0"` 定位自身与 AppDir 根目录，重新导出 `LD_LIBRARY_PATH="$APPDIR/usr/lib..."`，并在对应目录存在时导出 `PIPEWIRE_MODULE_DIR="$APPDIR/usr/lib/pipewire-0.3"`、`SPA_PLUGIN_DIR="$APPDIR/usr/lib/spa-0.2"`、`PIPEWIRE_CONFIG_DIR="$APPDIR/usr/share/pipewire"` 后 `exec` 内置工具，即使父进程（`ds5.audio.host_env()`）清除了 `LD_LIBRARY_PATH`/`PIPEWIRE_*` 也能自定位加载 AppDir 库、模块与 SPA 插件。Pulse 主路径工具 `pactl`/`parec`/`pacat` 必需；`pw-cli`/`pw-dump`/`pw-cat` 与 `usr/lib/pipewire-0.3`、`usr/lib/spa-0.2`、`usr/share/pipewire` 在构建机存在时打包（缺失仅警告）。
- GI typelibs（`usr/lib/girepository-1.0/`）、重新编译的 GSettings schemas、`hicolor` 图标（及构建机存在时的 Adwaita 图标主题）、桌面文件、根目录 PNG 图标与 `.DirIcon`、gdk-pixbuf loaders 与 `loaders.cache`。
- 文档与许可：`usr/share/doc/dualsense-linux/` 下打包 `VERSION`、`LICENSE`、`README.md`、`THIRD_PARTY_NOTICES.md` 与 `LICENSES/`（含 `PS5Haptics-MIT.txt`）；AppDir 根目录另有 `VERSION` 与 `LICENSE`。
- 桌面文件（根目录与 `usr/share/applications/dev.hpsy.DualSense.desktop`）的 `Exec=` 统一改写为 `Exec=AppRun`。
- 根目录 `AppRun`：设置 `APPDIR`、`PATH`、`LD_LIBRARY_PATH`、`GI_TYPELIB_PATH`、`GSETTINGS_SCHEMA_DIR`、`XDG_DATA_DIRS`、`DS5_LIB_DIR`、`PYTHONHOME`、`PYTHONPATH`（含 `usr/<platlibdir>/pythonX.Y/site-packages`）、`PYTHONDONTWRITEBYTECODE`、`PYTHONSAFEPATH`，在对应目录存在时导出 `PIPEWIRE_MODULE_DIR`/`SPA_PLUGIN_DIR`/`PIPEWIRE_CONFIG_DIR`，清除宿主的 GTK/GIO 模块覆盖变量；支持命令行模式：`--version` 打印 `DualSense Linux <version>`，`--check` 运行 `ds5.envcheck --mode appimage` 输出宿主环境检测报告与当前发行版修复命令，`--setup-root` / `--uninstall-system` 委托 `ds5.appimage` 通过 pkexec/sudo 执行/移除内置 `setup_root.sh` 系统配置。无参数时把 `loaders.cache` 中的 `@APPDIR@` 替换为实际目录并优先原子写入 `$XDG_RUNTIME_DIR/dualsense-linux-pixbuf.cache`（0600），无可用运行时目录时用 `mktemp` 唯一文件，失败则不设置 `GDK_PIXBUF_MODULE_FILE`；随后切换到 AppDir 根目录并 `exec` 内置 Python 运行 `-m ui.app`，避免当前目录的 `ui`/`ds5` 模块遮蔽内置代码。
- 仅当真实 AppImage 运行时（`APPIMAGE` 环境变量非空）首次启动 UI 会调用 `ds5.appimage.integrate_desktop()` 自动把桌面文件（`Exec` 指向 AppImage 绝对路径）与图标写入用户 XDG 目录，并在检测到系统权限未配置时弹出一次授权引导（标记文件默认位于 `~/.config/dualsense-linux/.appimage-system-setup-prompted`，遵循 `XDG_CONFIG_HOME`），点击“立即配置”通过 pkexec/sudo 执行内置 `setup_root.sh`；tar.gz 安装或直接运行 `build/AppDir/AppRun`（仅有 `APPDIR`）不会触发自动桌面集成或权限弹窗，避免污染用户桌面入口。
- 打包产物启动外部音频命令时会通过 `ds5/audio.py` 的 `host_env()` 清除 `LD_LIBRARY_PATH`、`LD_PRELOAD`、`LD_AUDIT`、`GCONV_PATH`、`LOCPATH`、`PYTHONPATH`、`PYTHONHOME`、`GI_TYPELIB_PATH`、`GSETTINGS_SCHEMA_DIR`、`GDK_PIXBUF_MODULE_FILE`、`PYTHONSAFEPATH`、`DS5_LIB_DIR`，保留 `XDG_RUNTIME_DIR`、`DBUS_SESSION_BUS_ADDRESS`、`PULSE_SERVER`、`DISPLAY` 等，避免 AppImage 捆绑库影响宿主工具；内置音频工具由前述自定位 wrapper 重新设置库路径。

## tar.gz 构建

脚本：`tools/build_tarball.sh`（构建不依赖 FUSE 的发行包）

```sh
# 构建 build/AppDir（调用 tools/build_appimage.sh --appdir-only，含自检）并打包
tools/build_tarball.sh

# 复用已存在的 build/AppDir，跳过 AppDir 构建
tools/build_tarball.sh --skip-build

# 环境变量等价写法
SKIP_BUILD=1 tools/build_tarball.sh
CONTROL=skip tools/build_tarball.sh

# 指定 AppDir 构建使用的 Python
PYTHON=/usr/bin/python3 tools/build_tarball.sh

# 覆盖版本（默认读取仓库根目录 VERSION）
VERSION=0.1.0 tools/build_tarball.sh
```

- 输出：`build/DualSense-Linux-<version>-<arch>.tar.gz`；暂存目录为 `build/DualSense-Linux-<version>-<arch>/`；版本默认取自根目录 `VERSION`（当前 `0.1.0`），可用 `VERSION` 环境变量覆盖。
- 解压后的目录布局与 `build/AppDir` 一致，并在根目录附带可执行的 `install.sh`：`AppRun`、`install.sh`、`usr/`、`VERSION`、`LICENSE`、`dev.hpsy.DualSense.desktop`、`.DirIcon`。
- `--skip-build` 跳过调用 `tools/build_appimage.sh --appdir-only`，要求已存在有效的 `build/AppDir/AppRun`，并校验 `build-info` 中的 `VERSION` 与 `ARCH` 是否与当前请求版本及构建主机一致；不匹配时报错，需重新构建或去掉 `--skip-build`。`--appdir-only` 为兼容选项（无操作，AppDir 始终按 `--appdir-only` 方式构建）；选项 `--help` 显示帮助。
- 环境变量：`VERSION`、`SKIP_BUILD=1`（或 `CONTROL=skip`/`skip-build`/`SKIP`/`SKIP_BUILD`）等价于 `--skip-build`；`PYTHON` 传递给 `tools/build_appimage.sh`。
- 架构映射同样只支持 `x86_64` 与 `aarch64`。tar.gz 不依赖 FUSE；与 AppImage 一样，其内置二进制要求宿主 glibc 不低于构建机，因此要兼容 Ubuntu 22.04 仍需在旧 glibc 基线（如 22.04 容器/虚拟机）中构建，发布构建请使用 `--release`/`DS5_ENFORCE_BASELINE=1` 或 `tools/build_release.sh`。

## 发布构建脚本（tools/build_release.sh）

`tools/build_release.sh` 用于在 Ubuntu 22.04 基线环境（glibc 2.35、Python 3.10）一键构建发布产物：

```sh
# 严格校验 tag 与 VERSION 一致后构建 AppImage、tar.gz 与 SHA256SUMS
tools/build_release.sh --tag v0.1.0

# 当前提交没有精确 tag 时不警告并继续
tools/build_release.sh --allow-untagged

# 只构建 AppDir 与 tar.gz（不调用 appimagetool、不需要 mksquashfs）
tools/build_release.sh --appdir-only
```

- 输出：`build/DualSense-Linux-<version>-<arch>.AppImage`、`build/DualSense-Linux-<version>-<arch>.tar.gz` 与 `build/SHA256SUMS`（校验命令：`(cd build && sha256sum -c SHA256SUMS)`）。`--appdir-only` 不生成 AppImage，`SHA256SUMS` 仅列出现有产物（tar.gz）。
- `--tag <tag>`：严格校验给定 tag 与 `VERSION` 一致（去掉 `refs/tags/` 前缀与开头 `v` 后比较；例如 `v0.1.0` 对应 `0.1.0`），不一致直接失败。不传 `--tag` 时会用 `git describe --tags --exact-match` 检测当前提交的精确 tag；检测到 tag 则校验，没有 tag 时默认警告并继续（`--allow-untagged` 静默继续）。
- `--appdir-only`：只调用 `build_appimage.sh --appdir-only --release` 构建/验证 AppDir，再打包 tar.gz。
- 环境变量：`VERSION`（覆盖 `VERSION` 文件）、`PYTHON`、`APPIMAGETOOL`。
- 脚本始终强制 `DS5_ENFORCE_BASELINE=1`；**不会自动下载或安装任何依赖/工具，也不会自动启动 Docker/Podman**。请在 Ubuntu 22.04 容器/虚拟机中准备好构建依赖后运行；缺少依赖时由 `build_appimage.sh` 打印手动安装提示并失败。在 glibc 高于 2.35 的系统上运行会因基线检查失败。

## CI 与发布流程

- `.github/workflows/ci.yml`：在 `ubuntu-22.04` 上安装测试/构建依赖，检查 `VERSION` 与 `tools/*.sh` 语法，使用 `xvfb-run` 运行单元测试（`python3 -m unittest discover -s tests -v`），并以 `DS5_ENFORCE_BASELINE=1` 执行 `tools/build_appimage.sh --appdir-only` 做 AppDir 冒烟构建。触发条件为推送到 `master`/`main`/`dev`、Pull Request 与手动 `workflow_dispatch`。
- `.github/workflows/release.yml`：推送 `v*` tag 时触发；在 `ubuntu-22.04` 上校验 tag 等于 `v${VERSION}` 且 runner 为 Ubuntu 22.04/glibc 2.35，安装构建依赖，下载固定版本 `appimagetool` 1.9.1 的 `x86_64` AppImage（校验 SHA256 `ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0`，使用 `APPIMAGE_EXTRACT_AND_RUN=1`）与固定 `type2-runtime` 20251108（校验 SHA256 `2fca8b443c92510f1483a883f60061ad09b46b978b2631c807cd873a47ec260d`，通过 `--runtime-file` 嵌入），构建 `DualSense-Linux-${VERSION}-x86_64.AppImage` 与 `.tar.gz`，校验产物并生成 `SHA256SUMS`；构建 job 只读、发布 job 才有 `contents: write` 权限，最后上传 AppImage、tar.gz 与 `SHA256SUMS` 到 GitHub Release（已存在 release 时覆盖同名资源）。
- 本地发布步骤（保留 `dev` 与 `master` 分支）：更新 `VERSION`（当前 `0.1.0`）→ 提交 → 创建 tag `git tag v0.1.0` → 推送 `git push origin dev master --tags`。推送 `v*` tag 后由 `release.yml` 自动发布。

## 安装脚本布局（tools/install.sh）

`tools/install.sh` 位于 tar.gz 根目录，在解压后的版本化目录（如 `DualSense-Linux-0.1.0-x86_64/`）中运行：

```sh
./install.sh [--no-root | --setup-root | --uninstall] [--help]
```

- 请用普通桌面用户运行安装/卸载：以 root 运行 `install.sh` 的安装/卸载会被拒绝（提示以普通用户运行，root 初始化会自行请求 sudo/pkexec）；只有 `--setup-root` 允许 root 直接执行。
- 环境变量：`XDG_DATA_HOME`（默认 `$HOME/.local/share`）。
- 默认安装位置：

| 项目 | 位置 |
| --- | --- |
| 应用目录 | `${XDG_DATA_HOME:-$HOME/.local/share}/dualsense-linux/app` |
| 启动器 | `$HOME/.local/bin/dualsense-linux`（内容为执行 `app/AppRun` 的 shell 包装） |
| 桌面文件 | `${XDG_DATA_HOME:-$HOME/.local/share}/applications/dev.hpsy.DualSense.desktop`（`Exec=` 改为启动器的绝对路径） |
| 图标 | `${XDG_DATA_HOME:-$HOME/.local/share}/icons/hicolor/<size>/apps/dev.hpsy.DualSense.*` |

- 包信息与架构校验：脚本读取 `usr/share/dualsense-linux/build-info` 中的 `ARCH` 与 `VERSION`；将 `ARCH`（`x86_64`/`amd64`、`aarch64`/`arm64` 归一化）与当前主机架构比较，不匹配时退出并提示下载对应架构的 tar.gz；`VERSION` 用于安装完成的版本提示。`build-info` 不存在时跳过架构校验。
- 安装（无选项）：复制解压目录内容到应用目录（不保留安装目录中的 `install.sh`；拒绝在已安装的 `app` 目录内运行；应用目录设为 `0700`），创建启动器、重写桌面文件 `Exec=`、安装图标并尝试刷新桌面/图标缓存；随后调用内置 `setup_root.sh`。调用 root 脚本前校验脚本为普通文件、非组/其他用户可写、所有者可信且各级父目录非共享可写（允许 `/tmp` 这类 sticky 目录），并把脚本内容快照读入内存；随后通过管道把快照交给 `sudo`/`pkexec /bin/sh -s --`（root 直接运行时同样先清环境、固定 `PATH`），不再让 root 打开用户可写路径。root 初始化失败时退出码非零，并提示在发行目录中重新运行 `./install.sh --setup-root`。
- `--no-root`：安装/卸载时跳过 root 级操作，并打印稍后执行 root 初始化的命令（`./install.sh --setup-root` 与手动执行内置 `setup_root.sh` 的命令）。
- `--setup-root`：只执行 root 初始化；优先使用当前发行目录的 `usr/share/dualsense-linux/tools/setup_root.sh`（若从发行目录执行即该目录脚本，避免误用已安装应用中的旧版），该路径不存在时回退到已安装应用目录的 `app/usr/share/dualsense-linux/tools/setup_root.sh`；不能与 `--no-root` 或 `--uninstall` 同时使用。
- `--uninstall`：先尝试通过 `setup_root.sh --uninstall` 移除 root 级系统配置（`--no-root` 时跳过；找不到 sudo/pkexec 或 root 脚本失败时警告并继续），再删除应用目录、启动器、桌面文件与用户图标并刷新缓存。安装后的应用目录不保留 `install.sh`，因此卸载需在保留的发行目录中执行 `./install.sh --uninstall`；若发行目录已删除，可用 `sudo sh ~/.local/share/dualsense-linux/app/usr/share/dualsense-linux/tools/setup_root.sh --uninstall` 移除系统级配置，再按需删除应用目录、`~/.local/bin/dualsense-linux`、桌面文件与图标（路径遵循 `XDG_DATA_HOME`/`HOME` 默认值）。
- 安装动作要求解压目录中有 `AppRun`；不接受位置参数。

## setup_root.sh 的行为

`tools/setup_root.sh` 需要 root 权限运行；AppImage 内置副本、tar.gz 的 `install.sh`、`tools/install-source.sh` 都会调用同一脚本：

```sh
sudo tools/setup_root.sh            # 加载模块、安装 udev/systemd 配置并立即应用权限
sudo tools/setup_root.sh --uninstall
```

桌面用户识别顺序：`SUDO_USER`（非 root）> `PKEXEC_UID` 对应用户 > `SUDO_UID` 对应用户 > `DS5_USER` 环境变量。若无法确定有效用户（例如直接以 root 登录且未设置 `DS5_USER`），脚本报错退出；用户名还要求不以 `-` 或数字开头、只含 `A-Za-z0-9._-`，且 UID 必须 >= 1000（拒绝 root 与系统账号），并通过 `getent passwd`（或 `/etc/passwd`）拒绝 `nologin`/`false` 等非登录 shell 的系统账号。因此应通过 `sudo`（从桌面用户）或 `pkexec` 调用；仅在直接以 root 运行时用 `DS5_USER=用户名` 指定目标用户。

安装流程：

1. 检查 `modprobe`；`modprobe vhci-hcd` 失败则退出（Debian/Ubuntu 提示安装 `linux-modules-extra-$(uname -r)`）；`modprobe hid_playstation` 与 `modprobe hid_generic` 失败仅警告（后者是蓝牙桥接切换物理手柄到 hid-generic 所需）。
2. 写入 `/etc/modules-load.d/dualsense-linux.conf`（`vhci-hcd`、`hid_playstation`、`hid_generic`），开机自动加载。
3. 安装 `/usr/local/libexec/dualsense-linux-perms.sh`（755）：遍历 `/sys/devices/platform/vhci_hcd.*/attach` 与 `detach`，将其 `chown` 给桌面用户并 `chmod 600`（不再使用 666）；同时检查旧版遗留的 `/sys/bus/hid/drivers/{playstation,hid-generic}/{bind,unbind}` 与 `/sys/module/hid/parameters/ignore_special_drivers`，若存在则恢复为 root 所有、`chmod 200`/`600`（全局 HID 驱动属性始终 root-only）。脚本立即执行一次以修复权限。
4. 安装严格 root helper `/usr/local/libexec/dualsense-linux-hid-driver`（`root:root`、755）及 sudoers 规则 `/etc/sudoers.d/dualsense-linux-hid-driver`（`TARGET_USER ALL=(root) NOPASSWD: /usr/local/libexec/dualsense-linux-hid-driver *`，存在 `visudo` 时先校验）。helper 仅接受 `switch <hid_id> generic|playstation`，校验 `hid_id` 与设备 `uevent` 的 `HID_ID`，临时设置并在退出时恢复 `ignore_special_drivers`，失败时回滚绑定（playstation 绑定失败回绑 hid-generic）；不会把全局 HID `bind`/`unbind` 暴露给用户。
5. 写入 `/etc/udev/rules.d/60-dualsense-linux-perms.rules`（当前版本标记 `version=4`）：
   - `vhci_hcd`/`hid`/`hid_playstation`/`hid_generic` 模块加载及 HID `add`/`bind` 事件重新运行权限脚本；
   - 对 `input/event*` 按父设备名匹配 `*054C:0CE6*`/`*054C:0DF2*` 设置 `ENV{LIBINPUT_IGNORE_DEVICE}="1"`（USB 与蓝牙均生效，hidraw/js 不受影响）；
   - USB/虚拟 USB（`0003:`）的 `hidraw` 与 `input` 节点设置 `MODE="0660", TAG+="uaccess"`；
   - 蓝牙（`0005:`）的 `hidraw` 与 `input` 节点仅设置 `OWNER="TARGET_USER", MODE="0600"`（不带 `uaccess`），使桥接可临时 `chmod 000` 隐藏并在停止时恢复；
   - 若存在 `udevadm`，执行 `udevadm control --reload-rules`、对 `hidraw`/`input` 触发 `change` 事件并 `settle`。
6. 若检测到 systemd（`/run/systemd/system` 存在且 `systemctl` 可用），写入并启用 `dualsense-linux-perms.service`（`Type=oneshot`，`ExecStart=/usr/local/libexec/dualsense-linux-perms.sh`，`RemainAfterExit=yes`，`WantedBy=multi-user.target`），并 `daemon-reload`、`enable`、`restart`。无 systemd 时给出警告，不安装开机服务。
7. 脚本可重复运行以修复权限属性；不会自动安装任何软件包或下载内容。

`--uninstall` 行为：

- 若检测到 systemd，先 `systemctl disable --now dualsense-linux-perms.service` 并 `daemon-reload`；
- 删除 `/etc/systemd/system/dualsense-linux-perms.service`、`/etc/udev/rules.d/60-dualsense-linux-perms.rules`、`/usr/local/libexec/dualsense-linux-perms.sh`、`/usr/local/libexec/dualsense-linux-hid-driver`、`/etc/sudoers.d/dualsense-linux-hid-driver`、`/etc/modules-load.d/dualsense-linux.conf`；
- 将 `vhci_hcd.*/{attach,detach}` 恢复为 `root` 所有、`chmod 200`（内核默认仅 root 可写），并把旧版遗留的 HID 驱动 `bind`/`unbind` 与 `ignore_special_drivers` 权限恢复为 root-only；若存在 `udevadm` 则重载规则、对 `hidraw`/`input` 触发 `change` 并 `settle`；
- 不会执行 `rmmod` 卸载内核模块，也不会删除用户目录中的配置或应用文件（这些由 `install.sh --uninstall` 清理）。
