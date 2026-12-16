# 构建、安装与 root 初始化

本文说明 AppImage / tar.gz 的构建方式、`tools/install.sh` 的安装布局，以及 `tools/setup_root.sh` 的系统级行为。构建脚本只使用本机已安装的工具与库，**不会自动下载或安装任何依赖**；缺少必要条件时会打印提示并以非零退出。

## AppImage 构建

脚本：`tools/build_appimage.sh`

```sh
# 只生成并验证自包含的 build/AppDir（不需要 appimagetool；含运行时导入自检）
tools/build_appimage.sh --appdir-only

# 生成 build/AppDir 并调用 appimagetool 生成默认 AppImage
tools/build_appimage.sh

# 指定输出路径
tools/build_appimage.sh /path/to/DualSense-Linux-x86_64.AppImage

# 指定 PATH 之外的 appimagetool
APPIMAGETOOL=/path/to/appimagetool tools/build_appimage.sh

# 指定构建 Python（默认 /usr/bin/python3）
PYTHON=/usr/bin/python3 tools/build_appimage.sh --appdir-only
```

- 默认输出：`build/DualSense-Linux-<arch>.AppImage`；`<arch>` 由 `uname -m` 映射为 `x86_64` 或 `aarch64`，仅支持这两种架构，不做交叉编译。
- `--appdir-only`：只生成并验证 `build/AppDir`，不调用 `appimagetool`；可直接运行 `build/AppDir/AppRun`。
- 环境变量：`APPIMAGETOOL`（默认 `appimagetool`）、`PYTHON`（默认 `/usr/bin/python3`）。
- 生成 AppDir 后会执行运行时导入自检：确认 `gi`、`Gtk`/`Adw`/`GdkPixbuf`、`numpy`、`scipy`、`ui.app`/`ui.tray`、`ds5.rnnoise` 从 AppDir 加载，GdkPixbuf 支持 `png` 且能加载根目录 PNG 图标；若打包了 `librnnoise.so.0`/`libopus.so.0` 还会验证可加载。自检失败以非零退出。

### 构建机依赖

`build_appimage.sh` 的检查项与提示对应的依赖：

| 依赖 | 用途/检查 | 备注 |
| --- | --- | --- |
| 基础命令 | `cp mkdir rm ln tar find sed readlink uname dirname basename chmod du grep sort tail awk mktemp ldd` | 缺少则退出 |
| Python 3 | 完整标准库（含 `os.py`）与 `sysconfig`；默认 `/usr/bin/python3`，可用 `PYTHON` 覆盖 | 会查询所选 Python 及 `/usr/bin/python3`、`.venv/bin/python` 的 `major.minor`，只使用相同版本的 site-packages |
| PyGObject（`gi`） | 打包进 AppDir 的 `site-packages` | 可从系统或 `.venv`（同 Python 版本）查找 |
| numpy、scipy | 打包进 AppDir 的 `site-packages`（含 `numpy.libs`/`scipy.libs` 若存在） | 优先使用 `.venv`，其次系统；可从 pip 或发行版包安装 |
| `libgtk-4.so.1`、`libadwaita-1.so.0`、`libgdk_pixbuf-2.0.so.0` | 必需共享库，打包进 AppDir | 缺失则退出 |
| GI typelibs | 需要 `Gtk-4.0`、`Adw-1`、`GdkPixbuf-2.0`、`GLib-2.0`、`Gio-2.0`、`GObject-2.0` | 缺失则退出 |
| GSettings schemas 目录 | 复制并重新编译到 AppDir | 缺失则退出 |
| `gdk-pixbuf-query-loaders` | 构建机存在外部 gdk-pixbuf loaders 目录时必需，用于生成 `loaders.cache` | 不存在可用 `GDK_PIXBUF_QUERY_LOADERS` 指定；无外部 loaders 时生成占位 cache |
| `glib-compile-schemas` | 重新编译 schemas | 缺失只警告，保留复制的 `gschemas.compiled` |
| `librsvg-2.so.2` | SVG 图标支持 | 缺失只警告，不打包 librsvg |
| `librnnoise.so.0`/`.so` | RNNoise 降噪（可选） | 缺失只警告，RNNoise 需宿主提供或不可用 |
| `libopus.so.0`/`.so` | 蓝牙桥接 Opus（可选） | 缺失只警告，桥接需宿主提供或不可用 |
| `appimagetool` | 生成 AppImage；`--appdir-only` 不需要 | 脚本不会下载：Arch 可从 AUR 安装（如 `paru -S appimagetool`），或从 AppImageKit Releases 下载后 `chmod +x` 并用 `APPIMAGETOOL` 指定 |
| `mksquashfs`（`squashfs-tools`） | `appimagetool` 打包 AppImage 时使用 | 脚本自身不直接检查，但打包 AppImage 需要 |
| `pkg-config` | 可选：辅助查找库、typelib、loaders 目录 | 不可用时回退常见路径 |

参考安装命令（包名随发行版版本可能变化）：

Arch Linux：

```sh
sudo pacman -S --needed python python-gobject gtk4 libadwaita gdk-pixbuf2 \
    librsvg glib2 gsettings-desktop-schemas opus rnnoise squashfs-tools
# appimagetool 从 AUR 或 AppImageKit Releases 获取
# numpy/scipy 可通过 python-numpy python-scipy 或 .venv pip 安装
```

Ubuntu 22.04：

```sh
sudo apt update
sudo apt install python3 python3-venv python3-pip python3-gi \
    gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-gdkpixbuf-2.0 \
    libgtk-4-1 libadwaita-1-0 libgdk-pixbuf-2.0-0 libgdk-pixbuf-2.0-dev \
    librsvg2-2 libglib2.0-bin gsettings-desktop-schemas libopus0 squashfs-tools
# numpy/scipy 可安装 python3-numpy python3-scipy 或 .venv pip install numpy scipy
# librnnoise0 视仓库提供可额外安装
# appimagetool 需手动从 AppImageKit Releases 下载并 chmod +x
```

Fedora：

```sh
sudo dnf install python3 python3-pip python3-gobject gtk4 libadwaita \
    gdk-pixbuf2 gdk-pixbuf2-devel librsvg2 glib2 gsettings-desktop-schemas \
    opus squashfs-tools
# numpy/scipy 可通过 python3-numpy python3-scipy 或 .venv pip 安装
# rnnoise/librnnoise 视仓库提供；appimagetool 需手动下载
```

### 在 Ubuntu 22.04 容器/虚拟机中构建与 glibc 说明

- AppImage 与 tar.gz **不打包 glibc 核心库**（`ld-linux*`、`libc`、`libm` 等），也不打包 GPU/图形驱动库（`libGL*`、`libEGL*`、`libGLX*`、`libGLES*`、`libOpenGL*`、`libglapi*`、`libdrm*`、`libgbm*`、`libvulkan*`、`libnvidia*`、`libcuda*` 等）。内置的 Python、GTK、numpy/scipy 以及打包的 `librnnoise`/`libopus` 等二进制要求宿主 glibc 不低于构建机。
- 要兼容 Ubuntu 22.04 宿主，请在 Ubuntu 22.04 容器或虚拟机中构建（例如挂载/克隆仓库，安装上面的构建依赖后运行 `tools/build_appimage.sh` 或 `tools/build_tarball.sh`）。在滚动发行版（如较新的 Arch，glibc 版本更高）上直接构建的产物通常无法在 22.04 运行。
- Ubuntu 22.04 自带 libadwaita 1.1.7，当前 UI 已兼容 libadwaita 1.1，可直接作为构建基线。若使用 `.venv` 安装 numpy/scipy，注意 venv 的 Python 版本需与构建 Python 一致（Ubuntu 22.04 为 Python 3.10），构建脚本只使用相同 `major.minor` 的 site-packages。
- 运行生成的 AppImage 需要 FUSE2（Ubuntu 22.04 默认无，安装 `libfuse2`；24.04 为 `libfuse2t64`），或使用 `--appimage-extract-and-run`。`appimagetool` 本身若是 AppImage 版本也有同样的 FUSE 要求。
- AppImage 运行仍依赖宿主提供音频命令行工具、`libasound.so.2`、BlueZ、内核模块与 `setup_root.sh`；详见 [compatibility.md](compatibility.md)。

### AppDir 内容与 AppRun 行为

`build/AppDir` 主要包含：

- `usr/share/dualsense-linux/`：`ds5/`、`ui/`、`data/`（排除缓存、tests、`.mimosa` 等）以及 `tools/setup_root.sh`。
- `usr/bin/pythonX.Y` 与 `usr/lib/pythonX.Y/`：选定的 Python 可执行文件、完整标准库（排除 `test`、`idlelib`、`tkinter`、`turtledemo`、`ensurepip`、`lib2to3`、`site-packages`、缓存、`_tkinter` 等）以及 `gi`、`numpy`、`scipy`（含可选 `numpy.libs`/`scipy.libs`）。
- `usr/lib/`：对 Python、扩展模块、GTK4、libadwaita、gdk-pixbuf loaders、librsvg、`librnnoise`、`libopus` 等执行 `ldd` 得到的共享库闭包（排除上述 glibc 核心库和图形驱动库）；`librnnoise.so.0` 与 `libopus.so.0` 还会按 SONAME 显式复制，供 `ctypes` 动态加载。
- GI typelibs（`usr/lib/girepository-1.0/`）、重新编译的 GSettings schemas、`hicolor` 图标（及构建机存在时的 Adwaita 图标主题）、桌面文件、根目录 PNG 图标与 `.DirIcon`、gdk-pixbuf loaders 与 `loaders.cache`。
- 根目录 `AppRun`：设置 `LD_LIBRARY_PATH`、`GI_TYPELIB_PATH`、`GSETTINGS_SCHEMA_DIR`、`XDG_DATA_DIRS`、`DS5_LIB_DIR`、`PYTHONHOME`、`PYTHONPATH`、`PYTHONDONTWRITEBYTECODE`、`PYTHONSAFEPATH=1`；将 `loaders.cache` 中的 `@APPDIR@` 替换为实际目录并优先原子写入 `$XDG_RUNTIME_DIR/dualsense-linux-pixbuf.cache`（0600），无可用运行时目录时用 `mktemp` 唯一文件，失败则不设置 `GDK_PIXBUF_MODULE_FILE`；最后切到 AppDir 根目录并 `exec` 内置 Python 运行 `-m ui.app`，避免调用者当前目录的 `ui`/`ds5` 模块遮蔽内置代码。
- 打包产物（AppImage/tar.gz）启动外部音频命令时会通过 `ds5/audio.py` 的 `host_env()` 清除 `LD_LIBRARY_PATH`、`LD_PRELOAD`、`LD_AUDIT`、`GCONV_PATH`、`LOCPATH`、`PYTHONPATH`、`PYTHONHOME`、`GI_TYPELIB_PATH`、`GSETTINGS_SCHEMA_DIR`、`GDK_PIXBUF_MODULE_FILE`、`PYTHONSAFEPATH`、`DS5_LIB_DIR`，保留 `XDG_RUNTIME_DIR`、`DBUS_SESSION_BUS_ADDRESS`、`PULSE_SERVER`、`DISPLAY` 等，避免 AppImage 捆绑库影响宿主工具。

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
```

- 输出：`build/DualSense-Linux-<arch>.tar.gz`；暂存目录为 `build/DualSense-Linux-<arch>/`。
- 解压后的目录布局与 `build/AppDir` 一致，并在根目录附带可执行的 `install.sh`：`AppRun`、`install.sh`、`usr/`、`dev.hpsy.DualSense.desktop`、`.DirIcon`。
- `--skip-build` 跳过调用 `tools/build_appimage.sh --appdir-only`，要求已存在有效的 `build/AppDir/AppRun`；`--appdir-only` 为兼容选项（无操作，AppDir 始终按 `--appdir-only` 方式构建）；选项 `--help` 显示帮助。
- 环境变量：`SKIP_BUILD=1`（或 `CONTROL=skip`/`skip-build`/`SKIP`/`SKIP_BUILD`）等价于 `--skip-build`；`PYTHON` 传递给 `tools/build_appimage.sh`。
- 架构映射同样只支持 `x86_64` 与 `aarch64`。tar.gz 不依赖 FUSE；与 AppImage 一样，其内置二进制要求宿主 glibc 不低于构建机，因此要兼容 Ubuntu 22.04 仍需在旧 glibc 基线（如 22.04 容器/虚拟机）中构建。

## 安装脚本布局（tools/install.sh）

`tools/install.sh` 位于 tar.gz 根目录，在解压后的目录中运行：

```sh
./install.sh [--no-root | --setup-root | --uninstall] [--help]
```

- 环境变量：`XDG_DATA_HOME`（默认 `$HOME/.local/share`）。
- 默认安装位置：

| 项目 | 位置 |
| --- | --- |
| 应用目录 | `${XDG_DATA_HOME:-$HOME/.local/share}/dualsense-linux/app` |
| 启动器 | `$HOME/.local/bin/dualsense-linux`（内容为执行 `app/AppRun` 的 shell 包装） |
| 桌面文件 | `${XDG_DATA_HOME:-$HOME/.local/share}/applications/dev.hpsy.DualSense.desktop`（`Exec=` 改为启动器的绝对路径） |
| 图标 | `${XDG_DATA_HOME:-$HOME/.local/share}/icons/hicolor/<size>/apps/dev.hpsy.DualSense.*` |

行为：

- 安装（无选项）：复制解压目录内容到应用目录（不保留安装目录中的 `install.sh`；拒绝在已安装的 `app` 目录内运行；应用目录设为 `0700`），创建启动器、重写桌面文件 `Exec=`、安装图标并尝试刷新桌面/图标缓存；随后调用 `app/usr/share/dualsense-linux/tools/setup_root.sh`。普通用户运行 `install.sh` 的安装/卸载（非 `--setup-root`）会被拒绝，`--setup-root` 才允许 root 直接执行。调用 root 脚本前校验脚本为普通文件、非组/其他可写、所有者可信且各级父目录非共享可写（允许 `/tmp` 这类 sticky 目录），并把脚本内容快照读入内存；随后通过管道把快照交给 `sudo`/`pkexec /bin/sh -s --`（root 直接运行时同样先清环境、固定 `PATH`），不再让 root 打开用户可写路径。root 初始化失败时退出码非零，并提示重新运行 `./install.sh --setup-root`。
- `--no-root`：安装/卸载时跳过 root 级操作，并打印稍后执行 root 初始化的命令。- `--setup-root`：只执行 root 初始化（通过 `app/usr/share/dualsense-linux/tools/setup_root.sh`，尚未安装时回退到解压目录的 `usr/share/dualsense-linux/tools/setup_root.sh`）；不能与 `--no-root` 或 `--uninstall` 同时使用。
- `--uninstall`：先尝试通过 `setup_root.sh --uninstall` 移除 root 级系统配置（`--no-root` 时跳过；找不到 sudo/pkexec 时警告并继续），再删除应用目录、启动器、桌面文件与用户图标并刷新缓存。
- 安装动作要求解压目录中有 `AppRun`；不接受位置参数。

## setup_root.sh 的行为

`tools/setup_root.sh` 需要 root 权限运行：

```sh
sudo tools/setup_root.sh            # 加载模块、安装 udev/systemd 配置并立即应用权限
sudo tools/setup_root.sh --uninstall
```

桌面用户识别顺序：`SUDO_USER`（非 root）> `PKEXEC_UID` 对应用户 > `SUDO_UID` 对应用户 > `DS5_USER` 环境变量。若无法确定有效用户（例如直接以 root 登录且未设置 `DS5_USER`），脚本报错退出；用户名还要求不以 `-` 或数字开头、只含 `A-Za-z0-9._-`，且 UID 不能为 0。因此应通过 `sudo`（从桌面用户）或 `pkexec` 调用；仅在直接以 root 运行时用 `DS5_USER=用户名` 指定目标用户。

安装流程：

1. 检查 `modprobe`；`modprobe vhci-hcd` 失败则退出（Debian/Ubuntu 提示安装 `linux-modules-extra-$(uname -r)`）；`modprobe hid_playstation` 失败仅警告。
2. 写入 `/etc/modules-load.d/dualsense-linux.conf`（`vhci-hcd`、`hid_playstation`），开机自动加载。
3. 安装 `/usr/local/libexec/dualsense-linux-perms.sh`（755）：遍历 `/sys/devices/platform/vhci_hcd.*/attach` 与 `detach`，将其 `chown` 给桌面用户并 `chmod 600`（不再使用 666）；同时检查旧版遗留的 `/sys/bus/hid/drivers/{playstation,hid-generic}/{bind,unbind}`，若存在则恢复为 root 所有、`chmod 200`。脚本立即执行一次以修复权限。
4. 写入 `/etc/udev/rules.d/60-dualsense-linux-perms.rules`：
   - `vhci_hcd`/`hid_playstation` 模块加载及 HID `add`/`bind` 事件重新运行权限脚本；
   - 对 `hidraw` 与 `input` 子系统按父设备名匹配 `*054C:0CE6*` 与 `*054C:0DF2*`（覆盖 USB 与蓝牙、DualSense 与 DualSense Edge），设置 `MODE="0660", TAG+="uaccess"`。
   - 若存在 `udevadm`，执行 `udevadm control --reload-rules`、对 `hidraw`/`input` 触发 `change` 事件并 `settle`。
5. 若检测到 systemd（`/run/systemd/system` 存在且 `systemctl` 可用），写入并启用 `dualsense-linux-perms.service`（`Type=oneshot`，`ExecStart=/usr/local/libexec/dualsense-linux-perms.sh`，`RemainAfterExit=yes`，`WantedBy=multi-user.target`），并 `daemon-reload`、`enable`、`restart`。无 systemd 时给出警告，不安装开机服务。
6. 脚本可重复运行以修复权限属性；不会自动安装任何软件包或下载内容。

`--uninstall` 行为：

- 若检测到 systemd，先 `systemctl disable --now dualsense-linux-perms.service` 并 `daemon-reload`；
- 删除 `/etc/systemd/system/dualsense-linux-perms.service`、`/etc/udev/rules.d/60-dualsense-linux-perms.rules`、`/usr/local/libexec/dualsense-linux-perms.sh`、`/etc/modules-load.d/dualsense-linux.conf`；
- 将 `vhci_hcd.*/{attach,detach}` 恢复为 `root` 所有、`chmod 200`（内核默认仅 root 可写），并把旧版遗留的 HID 驱动 `bind`/`unbind` 权限恢复为 root-only；若存在 `udevadm` 则重载规则、对 `hidraw`/`input` 触发 `change` 并 `settle`；
- 不会执行 `rmmod` 卸载内核模块，也不会删除用户目录中的配置或应用文件（这些由 `install.sh --uninstall` 清理）。
