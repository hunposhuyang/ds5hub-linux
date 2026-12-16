#!/usr/bin/env bash
# Build a self-contained AppDir (and optionally an AppImage) for DualSense Linux.
# After generating the AppDir the script runs a runtime import self-check
# before reporting success.
#
# This script never downloads or installs external tools/dependencies.  It only
# uses what is already installed on the build machine and prints manual install
# hints when something is missing.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd -P)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd -P)"
BUILD_DIR="$REPO_ROOT/build"
APP_DIR="$BUILD_DIR/AppDir"
APP_DATA_ROOT="$APP_DIR/usr/share/dualsense-linux"

usage() {
    cat <<'EOF'
用法: tools/build_appimage.sh [--appdir-only] [output.AppImage]

构建自包含的 build/AppDir，并在需要时用 appimagetool 生成 AppImage。

选项:
  --appdir-only   只构建并验证 build/AppDir（含运行时导入自检），不调用 appimagetool
  -h, --help      显示本帮助

环境变量:
  APPIMAGETOOL    appimagetool 可执行文件路径或命令名（默认: appimagetool）
  PYTHON          构建时使用的 Python 解释器（默认: /usr/bin/python3）

默认输出: build/DualSense-Linux-<arch>.AppImage
          （<arch> 由 uname -m 映射为 x86_64 或 aarch64）

注意: 本脚本不会自动下载或安装任何外部依赖/工具；缺少工具或包时会给出提示并退出。
EOF
}

die() { printf '错误: %s\n' "$*" >&2; exit 1; }
warn() { printf '警告: %s\n' "$*" >&2; }
info() { printf '%s\n' "$*"; }

USE_APPIMAGETOOL=1
OUTPUT=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --appdir-only)
            USE_APPIMAGETOOL=0
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        --)
            shift
            while [ "$#" -gt 0 ]; do
                [ -z "$OUTPUT" ] || die "只能指定一个输出文件"
                OUTPUT="$1"
                shift
            done
            ;;
        -*)
            printf '错误: 未知选项: %s\n' "$1" >&2
            usage >&2
            exit 2
            ;;
        *)
            [ -z "$OUTPUT" ] || die "只能指定一个输出文件"
            OUTPUT="$1"
            shift
            ;;
    esac
done

RAW_ARCH="$(uname -m)"
case "$RAW_ARCH" in
    x86_64) APP_ARCH="x86_64" ;;
    aarch64|arm64) APP_ARCH="aarch64" ;;
    *) die "不支持的构建架构: $RAW_ARCH（仅支持 x86_64 与 aarch64）" ;;
esac
if [ -z "$OUTPUT" ]; then
    OUTPUT="$BUILD_DIR/DualSense-Linux-${APP_ARCH}.AppImage"
fi

# ---------------------------------------------------------------------------
# appimagetool check (skipped for --appdir-only)
# ---------------------------------------------------------------------------
APPIMAGETOOL_CMD=""
if [ "$USE_APPIMAGETOOL" -eq 1 ]; then
    appimagetool_req="${APPIMAGETOOL:-appimagetool}"
    if [ -x "$appimagetool_req" ] && [ ! -d "$appimagetool_req" ]; then
        APPIMAGETOOL_CMD="$appimagetool_req"
    elif command -v "$appimagetool_req" >/dev/null 2>&1; then
        APPIMAGETOOL_CMD="$(command -v "$appimagetool_req")"
    else
        cat >&2 <<'EOF'
错误: 未找到 appimagetool，无法生成 AppImage。
本脚本不会自动下载或安装 appimagetool。请手动安装后重试：
  Arch Linux:
    - 从 AUR 安装，例如: paru -S appimagetool 或 yay -S appimagetool
    - 或手动从 AppImageKit 官方 Releases 下载 appimagetool-x86_64.AppImage，
      chmod +x 后设置环境变量 APPIMAGETOOL=/path/to/appimagetool
  Debian/Ubuntu/Fedora 等:
    - 手动从 AppImageKit 官方 Releases 下载对应架构的 appimagetool AppImage，
      chmod +x 后设置 APPIMAGETOOL=/path/to/appimagetool（或放入 PATH）
如果只需要生成并验证 AppDir，请运行:
  tools/build_appimage.sh --appdir-only
EOF
        exit 1
    fi
fi

# ---------------------------------------------------------------------------
# Basic tools
# ---------------------------------------------------------------------------
MISSING_CMDS=()
for cmd in cp mkdir rm ln tar find sed readlink uname dirname basename chmod \
           du grep sort tail awk mktemp ldd; do
    command -v "$cmd" >/dev/null 2>&1 || MISSING_CMDS+=("$cmd")
done
if [ "${#MISSING_CMDS[@]}" -gt 0 ]; then
    printf '错误: 缺少必要命令: %s\n' "${MISSING_CMDS[*]}" >&2
    cat >&2 <<'EOF'
请手动安装基础工具（本脚本不会自动安装）：
  Arch Linux:     sudo pacman -S coreutils findutils tar sed glibc binutils
  Debian/Ubuntu:  sudo apt install coreutils findutils tar sed libc-bin binutils
  Fedora:         sudo dnf install coreutils findutils tar sed glibc-common binutils
EOF
    exit 1
fi

# ---------------------------------------------------------------------------
# Python discovery and site-packages detection
# ---------------------------------------------------------------------------
PYTHON_REQ="${PYTHON:-/usr/bin/python3}"
if [ -x "$PYTHON_REQ" ] && [ ! -d "$PYTHON_REQ" ]; then
    PYTHON_BIN="$PYTHON_REQ"
elif command -v "$PYTHON_REQ" >/dev/null 2>&1; then
    PYTHON_BIN="$(command -v "$PYTHON_REQ")"
else
    cat >&2 <<EOF
错误: 未找到 Python 解释器: $PYTHON_REQ
请手动安装 Python 3 完整运行时（含标准库与 sysconfig），或通过 PYTHON=/path/to/python3 指定。
  Arch Linux:     sudo pacman -S python
  Debian/Ubuntu:  sudo apt install python3 python3-venv
  Fedora:         sudo dnf install python3
EOF
    exit 1
fi
PYTHON_REAL="$(readlink -f -- "$PYTHON_BIN")"
[ -x "$PYTHON_REAL" ] || die "Python 解释器不可执行: $PYTHON_BIN"

py_eval() {
    local py="$1" code="$2"
    (
        unset PYTHONHOME PYTHONPATH PYTHONSTARTUP
        "$py" -s -c "$code"
    )
}

PY_VER="$(py_eval "$PYTHON_BIN" 'import sys; print("%d.%d" % sys.version_info[:2])')" \
    || die "无法查询 Python 版本: $PYTHON_BIN"
[[ "$PY_VER" =~ ^[0-9]+\.[0-9]+$ ]] || die "无法解析 Python 版本: $PY_VER"

SEL_STDLIB="$(py_eval "$PYTHON_BIN" 'import sysconfig; print(sysconfig.get_path("stdlib") or "")')" \
    || die "无法通过 sysconfig 查询 stdlib 路径"
SEL_PLATSTDLIB="$(py_eval "$PYTHON_BIN" 'import sysconfig; print(sysconfig.get_path("platstdlib") or "")')" \
    || true
if [ -n "$SEL_STDLIB" ] && [ -f "$SEL_STDLIB/os.py" ]; then
    STDLIB_DIR="$SEL_STDLIB"
elif [ -n "$SEL_PLATSTDLIB" ] && [ -f "$SEL_PLATSTDLIB/os.py" ]; then
    STDLIB_DIR="$SEL_PLATSTDLIB"
else
    die "未找到完整的 Python 标准库（stdio: ${SEL_STDLIB:-?}, platstdlib: ${SEL_PLATSTDLIB:-?}）；请安装完整 python3 运行时（含标准库）。"
fi
MULTIARCH="$(py_eval "$PYTHON_BIN" 'import sysconfig; print(sysconfig.get_config_var("MULTIARCH") or "")' || true)"

py_site_dirs() {
    local py="$1"
    py_eval "$py" '
import sysconfig
paths = []
for key in ("purelib", "platlib"):
    try:
        p = sysconfig.get_path(key)
    except Exception:
        p = None
    if p:
        paths.append(p)
try:
    import site
    paths.extend(site.getsitepackages())
except Exception:
    pass
seen = set()
for p in paths:
    if p and p not in seen:
        seen.add(p)
        print(p)
' || true
}

declare -a VENV_SITE_DIRS=()
declare -a SYS_SITE_DIRS=()
declare -A SITE_KEYS=()
_add_sys_site() {
    local d="$1"
    [ -n "$d" ] && [ -d "$d" ] || return 0
    local k="sys:$d"
    [ -n "${SITE_KEYS[$k]+x}" ] && return 0
    SITE_KEYS[$k]=1
    SYS_SITE_DIRS+=("$d")
}
_add_venv_site() {
    local d="$1"
    [ -n "$d" ] && [ -d "$d" ] || return 0
    local k="venv:$d"
    [ -n "${SITE_KEYS[$k]+x}" ] && return 0
    SITE_KEYS[$k]=1
    VENV_SITE_DIRS+=("$d")
}

py_major_minor() {
    local py="$1" ver
    [ -x "$py" ] || return 1
    ver="$(py_eval "$py" 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null)" || return 1
    printf '%s\n' "$ver"
}

_add_sys_interpreter_sites() {
    local py="$1" ver d
    [ -x "$py" ] || return 0
    if ! ver="$(py_major_minor "$py")"; then
        warn "无法查询 Python 版本，跳过其 site-packages: $py"
        return 0
    fi
    if [ "$ver" != "$PY_VER" ]; then
        info "跳过 Python $ver（构建 Python 为 $PY_VER）的 site-packages: $py"
        return 0
    fi
    while IFS= read -r d; do _add_sys_site "$d"; done < <(py_site_dirs "$py")
}

_add_venv_interpreter_sites() {
    local py="$1" ver d
    [ -x "$py" ] || return 0
    if ! ver="$(py_major_minor "$py")"; then
        warn "无法查询 Python 版本，跳过其 site-packages: $py"
        return 0
    fi
    if [ "$ver" != "$PY_VER" ]; then
        info "跳过 .venv Python $ver（构建 Python 为 $PY_VER）的 site-packages: $py"
        return 0
    fi
    while IFS= read -r d; do _add_venv_site "$d"; done < <(py_site_dirs "$py")
}

_add_sys_interpreter_sites "$PYTHON_BIN"
if [ -x /usr/bin/python3 ]; then
    _add_sys_interpreter_sites /usr/bin/python3
fi
if [ -x "$REPO_ROOT/.venv/bin/python" ]; then
    _add_venv_interpreter_sites "$REPO_ROOT/.venv/bin/python"
fi
for d in "$REPO_ROOT/.venv/lib/python$PY_VER/site-packages" \
         "$REPO_ROOT/.venv/lib64/python$PY_VER/site-packages"; do
    if [ -d "$d" ]; then _add_venv_site "$d"; fi
done

find_in_order() {
    local name="$1"
    shift
    local d
    for d in "$@"; do
        if [ -d "$d/$name" ]; then
            printf '%s\n' "$d/$name"
            return 0
        fi
    done
    return 1
}

GI_SRC="$(find_in_order gi "${SYS_SITE_DIRS[@]}" "${VENV_SITE_DIRS[@]}" || true)"
NUMPY_SRC="$(find_in_order numpy "${VENV_SITE_DIRS[@]}" "${SYS_SITE_DIRS[@]}" || true)"
SCIPY_SRC="$(find_in_order scipy "${VENV_SITE_DIRS[@]}" "${SYS_SITE_DIRS[@]}" || true)"
NUMPY_LIBS_SRC="$(find_in_order numpy.libs "${VENV_SITE_DIRS[@]}" "${SYS_SITE_DIRS[@]}" || true)"
SCIPY_LIBS_SRC="$(find_in_order scipy.libs "${VENV_SITE_DIRS[@]}" "${SYS_SITE_DIRS[@]}" || true)"

# ---------------------------------------------------------------------------
# System library / asset discovery
# ---------------------------------------------------------------------------
declare -a LIB_DIRS=()
declare -A LIB_DIR_KEYS=()
_add_lib_dir() {
    local d="$1"
    [ -n "$d" ] && [ -d "$d" ] || return 0
    [ -n "${LIB_DIR_KEYS[$d]+x}" ] && return 0
    LIB_DIR_KEYS[$d]=1
    LIB_DIRS+=("$d")
}

declare -a LIB_DIR_CANDIDATES=()
if command -v pkg-config >/dev/null 2>&1; then
    for pkg in gtk4 libadwaita-1 gdk-pixbuf-2.0 librsvg-2.0 glib-2.0; do
        LIB_DIR_CANDIDATES+=("$(pkg-config --variable=libdir "$pkg" 2>/dev/null || true)")
    done
fi
LIB_DIR_CANDIDATES+=(/usr/lib /usr/lib64 /lib /lib64 /usr/local/lib)
if [ -n "$MULTIARCH" ]; then
    LIB_DIR_CANDIDATES+=("/usr/lib/$MULTIARCH" "/lib/$MULTIARCH")
fi
LIB_DIR_CANDIDATES+=("/usr/lib/${RAW_ARCH}-linux-gnu" "/lib/${RAW_ARCH}-linux-gnu")
for d in "${LIB_DIR_CANDIDATES[@]}"; do _add_lib_dir "$d"; done

find_library_file() {
    local soname="$1" d cand
    for d in "${LIB_DIRS[@]}"; do
        if [ -e "$d/$soname" ] && [ ! -d "$d/$soname" ]; then
            printf '%s\n' "$d/$soname"
            return 0
        fi
    done
    if command -v ldconfig >/dev/null 2>&1; then
        while IFS= read -r cand; do
            if [ -n "$cand" ] && [ -e "$cand" ] && [ ! -d "$cand" ]; then
                printf '%s\n' "$cand"
                return 0
            fi
        done < <(ldconfig -p 2>/dev/null | awk -v s="$soname" \
            '$1 == s && $0 !~ /lib32|x86-32|i[3-6]86/ { print $NF }')
    fi
    return 1
}

GTK_LIB="$(find_library_file libgtk-4.so.1 || true)"
ADW_LIB="$(find_library_file libadwaita-1.so.0 || true)"
GDK_PIX_LIB="$(find_library_file libgdk_pixbuf-2.0.so.0 || true)"
RSVG_LIB="$(find_library_file librsvg-2.so.2 || true)"
RNNOISE_LIB="$(find_library_file librnnoise.so.0 || true)"
if [ -z "$RNNOISE_LIB" ]; then
    RNNOISE_LIB="$(find_library_file librnnoise.so || true)"
fi
OPUS_LIB="$(find_library_file libopus.so.0 || true)"
if [ -z "$OPUS_LIB" ]; then
    OPUS_LIB="$(find_library_file libopus.so || true)"
fi

# GI typelibs
TYPELIB_DIR=""
_pc_typelib_old=""
_pc_typelib_new=""
if command -v pkg-config >/dev/null 2>&1; then
    _pc_typelib_old="$(pkg-config --variable=typelibdir gobject-introspection-1.0 2>/dev/null || true)"
    _pc_typelib_new="$(pkg-config --variable=typelibdir girepository-2.0 2>/dev/null || true)"
fi
TYPELIB_CANDIDATES=("$_pc_typelib_new" "$_pc_typelib_old"
    /usr/lib/girepository-1.0 /usr/lib64/girepository-1.0
    /usr/local/lib/girepository-1.0)
if [ -n "$MULTIARCH" ]; then
    TYPELIB_CANDIDATES+=("/usr/lib/$MULTIARCH/girepository-1.0"
        "/lib/$MULTIARCH/girepository-1.0")
fi
for d in "${TYPELIB_CANDIDATES[@]}"; do
    if [ -n "$d" ] && [ -d "$d" ]; then
        if [ -f "$d/Adw-1.typelib" ] || [ -f "$d/Gtk-4.0.typelib" ]; then
            TYPELIB_DIR="$d"
            break
        fi
    fi
done

# GSettings schemas
SCHEMAS_DIR=""
for d in /usr/share/glib-2.0/schemas /usr/local/share/glib-2.0/schemas; do
    if [ -d "$d" ] && { [ -f "$d/gschemas.compiled" ] || compgen -G "$d/*.gschema.xml" >/dev/null; }; then
        SCHEMAS_DIR="$d"
        break
    fi
done

# gdk-pixbuf query-loaders + optional external loader modules
GDK_QUERY_LOADERS="${GDK_PIXBUF_QUERY_LOADERS:-}"
if [ -z "$GDK_QUERY_LOADERS" ]; then
    if command -v gdk-pixbuf-query-loaders >/dev/null 2>&1; then
        GDK_QUERY_LOADERS="$(command -v gdk-pixbuf-query-loaders)"
    elif command -v pkg-config >/dev/null 2>&1; then
        _pc_query="$(pkg-config --variable=gdk_pixbuf_query_loaders gdk-pixbuf-2.0 2>/dev/null || true)"
        if [ -n "$_pc_query" ] && [ -x "$_pc_query" ]; then
            GDK_QUERY_LOADERS="$_pc_query"
        fi
    fi
fi

LOADERS_SRC=""
LOADERS_CANDIDATES=()
_pc_moduledir=""
_pc_gdk_libdir=""
if command -v pkg-config >/dev/null 2>&1; then
    _pc_moduledir="$(pkg-config --variable=gdk_pixbuf_moduledir gdk-pixbuf-2.0 2>/dev/null || true)"
    _pc_gdk_libdir="$(pkg-config --variable=libdir gdk-pixbuf-2.0 2>/dev/null || true)"
fi
LOADERS_CANDIDATES+=("$_pc_moduledir")
if [ -n "$_pc_gdk_libdir" ]; then
    LOADERS_CANDIDATES+=("$_pc_gdk_libdir/gdk-pixbuf-2.0/2.10.0/loaders")
fi
LOADERS_CANDIDATES+=(/usr/lib/gdk-pixbuf-2.0/2.10.0/loaders
    /usr/lib64/gdk-pixbuf-2.0/2.10.0/loaders
    /usr/local/lib/gdk-pixbuf-2.0/2.10.0/loaders)
if [ -n "$MULTIARCH" ]; then
    LOADERS_CANDIDATES+=("/usr/lib/$MULTIARCH/gdk-pixbuf-2.0/2.10.0/loaders")
fi
for d in "${LOADERS_CANDIDATES[@]}"; do
    if [ -n "$d" ] && [ -d "$d" ]; then
        if find "$d" -maxdepth 1 \( -type f -o -type l \) -name '*.so' -print -quit | grep -q .; then
            LOADERS_SRC="$d"
            break
        fi
    fi
done

# Desktop file and icon
DESKTOP_SRC="$REPO_ROOT/data/applications/dev.hpsy.DualSense.desktop"
ICON_SRC="$REPO_ROOT/data/icons/hicolor/256x256/apps/dev.hpsy.DualSense.png"
if [ ! -f "$ICON_SRC" ]; then
    ICON_SRC="$(find "$REPO_ROOT/data/icons/hicolor" -type f -name 'dev.hpsy.DualSense.png' 2>/dev/null | sort | tail -n 1 || true)"
fi

# ---------------------------------------------------------------------------
# Collect preflight errors with actionable hints
# ---------------------------------------------------------------------------
FATAL_ERRORS=()
add_fatal() { FATAL_ERRORS+=("$1"); }

for d in "$REPO_ROOT/ds5" "$REPO_ROOT/ui" "$REPO_ROOT/data"; do
    [ -d "$d" ] || add_fatal "仓库缺少目录: ${d#$REPO_ROOT/}"
done
[ -f "$DESKTOP_SRC" ] || add_fatal "仓库缺少桌面文件: data/applications/dev.hpsy.DualSense.desktop（请确认在完整仓库中运行）"
[ -n "$ICON_SRC" ] && [ -f "$ICON_SRC" ] || add_fatal "仓库缺少图标: data/icons/hicolor/.../dev.hpsy.DualSense.png"

if [ -z "$GI_SRC" ]; then
    add_fatal "未找到 Python 模块 gi（PyGObject）。安装示例: Arch: sudo pacman -S python-gobject; Debian/Ubuntu: sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1; Fedora: sudo dnf install python3-gobject gtk4 libadwaita"
fi
if [ -z "$NUMPY_SRC" ]; then
    add_fatal "未找到 numpy。安装示例: 在项目根目录创建 .venv 后执行 .venv/bin/pip install numpy scipy，或安装发行版 numpy 包。本脚本不会自动安装。"
fi
if [ -z "$SCIPY_SRC" ]; then
    add_fatal "未找到 scipy。安装示例: 在项目根目录创建 .venv 后执行 .venv/bin/pip install numpy scipy，或安装发行版 scipy 包。本脚本不会自动安装。"
fi

if [ -z "$GTK_LIB" ]; then
    add_fatal "未找到 libgtk-4.so.1。安装示例: Arch: sudo pacman -S gtk4; Debian/Ubuntu: sudo apt install libgtk-4-1; Fedora: sudo dnf install gtk4"
fi
if [ -z "$ADW_LIB" ]; then
    add_fatal "未找到 libadwaita-1.so.0。安装示例: Arch: sudo pacman -S libadwaita; Debian/Ubuntu: sudo apt install libadwaita-1-0; Fedora: sudo dnf install libadwaita"
fi
if [ -z "$GDK_PIX_LIB" ]; then
    add_fatal "未找到 libgdk_pixbuf-2.0.so.0。安装示例: Arch: sudo pacman -S gdk-pixbuf2; Debian/Ubuntu: sudo apt install libgdk-pixbuf-2.0-0; Fedora: sudo dnf install gdk-pixbuf2"
fi
if [ -z "$RSVG_LIB" ]; then
    warn "未找到 librsvg-2.so.2；将不打包 librsvg。SVG 图标可能无法由宿主加载器渲染。安装示例: Arch: librsvg; Debian/Ubuntu: librsvg2-2; Fedora: librsvg2"
fi

if [ -z "$TYPELIB_DIR" ]; then
    add_fatal "未找到 GI typelib 目录（如 /usr/lib/girepository-1.0）。安装示例: Arch: sudo pacman -S gtk4 libadwaita python-gobject; Debian/Ubuntu: sudo apt install gir1.2-gtk-4.0 gir1.2-adw-1 python3-gi; Fedora: sudo dnf install gtk4 libadwaita python3-gobject"
else
    for t in Gtk-4.0.typelib Adw-1.typelib GdkPixbuf-2.0.typelib GLib-2.0.typelib Gio-2.0.typelib GObject-2.0.typelib; do
        if [ ! -f "$TYPELIB_DIR/$t" ]; then
            add_fatal "GI typelib 缺少 $t（目录: $TYPELIB_DIR）。请手动安装对应开发包，例如 Arch: gtk4 libadwaita; Debian/Ubuntu: gir1.2-gtk-4.0 gir1.2-adw-1; Fedora: gtk4 libadwaita"
        fi
    done
fi

if [ -z "$SCHEMAS_DIR" ]; then
    add_fatal "未找到 GSettings schemas 目录（如 /usr/share/glib-2.0/schemas）。安装示例: Arch: sudo pacman -S glib2 gsettings-desktop-schemas; Debian/Ubuntu: sudo apt install libglib2.0-0 gsettings-desktop-schemas; Fedora: sudo dnf install glib2 gsettings-desktop-schemas"
fi

if [ -n "$LOADERS_SRC" ] && [ -z "$GDK_QUERY_LOADERS" ]; then
    add_fatal "在 $LOADERS_SRC 找到 gdk-pixbuf 加载器，但未找到 gdk-pixbuf-query-loaders。安装示例: Arch: sudo pacman -S gdk-pixbuf2; Debian/Ubuntu: sudo apt install libgdk-pixbuf-2.0-dev; Fedora: sudo dnf install gdk-pixbuf2-devel；或通过 GDK_PIXBUF_QUERY_LOADERS=/path/to/gdk-pixbuf-query-loaders 指定。"
fi

if [ "${#FATAL_ERRORS[@]}" -gt 0 ]; then
    echo "错误: 构建前检查失败:" >&2
    for e in "${FATAL_ERRORS[@]}"; do
        printf '  - %s\n' "$e" >&2
    done
    echo "提示: 本脚本不会自动下载或安装任何依赖；请手动安装后重试。" >&2
    exit 1
fi

if [ -z "$RNNOISE_LIB" ]; then
    warn "未找到 librnnoise.so.0/librnnoise.so；AppDir 将不包含 RNNoise（应用仍可运行，RNNoise 降噪不可用）。如需打包请手动安装 rnnoise/librnnoise 后重新构建。"
else
    info "使用 librnnoise: $RNNOISE_LIB"
fi
if [ -z "$OPUS_LIB" ]; then
    warn "未找到 libopus.so.0/libopus.so；AppDir 将不包含 libopus（蓝牙桥接的 Opus 编解码可能不可用，除非宿主提供该库）。如需打包请手动安装对应包后重新构建（Arch: opus；Debian/Ubuntu: libopus0；Fedora: opus）。"
else
    info "使用 libopus: $OPUS_LIB"
fi
if [ -z "$LOADERS_SRC" ]; then
    info "未找到 gdk-pixbuf 外部 loaders 目录；将生成仅含占位符的空 loaders.cache（使用内置加载器）。"
fi

info "Python: $PYTHON_BIN ($PY_VER)"
info "stdlib: $STDLIB_DIR"
info "gi:     $GI_SRC"
info "numpy:  $NUMPY_SRC"
info "scipy:  $SCIPY_SRC"

# ---------------------------------------------------------------------------
# Build AppDir
# ---------------------------------------------------------------------------
rm -rf -- "$APP_DIR"
mkdir -p -- "$APP_DIR/usr/bin" "$APP_DIR/usr/lib/python$PY_VER/site-packages" \
    "$APP_DIR/usr/lib/girepository-1.0" "$APP_DIR/usr/share/applications" \
    "$APP_DIR/usr/share/icons" "$APP_DATA_ROOT"

# Application code: ds5/, ui/, data/ (no caches, VCS, tests, .mimosa, build)
(
    cd -- "$REPO_ROOT"
    tar --exclude='__pycache__' --exclude='*.pyc' --exclude='*.pyo' \
        --exclude='.mimosa' --exclude='.git' --exclude='.venv' --exclude='build' \
        -cf - ds5 ui data
) | tar -C "$APP_DIR/usr/share/dualsense-linux" -xf -
find "$APP_DATA_ROOT" \( -name '__pycache__' -o -name '.mimosa' -o -name '.git' -o -name '.venv' \) \
    -prune -exec rm -rf -- {} +
find "$APP_DATA_ROOT" -type f \( -name '*.pyc' -o -name '*.pyo' \) -delete

if [ -f "$REPO_ROOT/tools/setup_root.sh" ]; then
    mkdir -p "$APP_DATA_ROOT/tools"
    cp -p -- "$REPO_ROOT/tools/setup_root.sh" "$APP_DATA_ROOT/tools/setup_root.sh"
    chmod 755 "$APP_DATA_ROOT/tools/setup_root.sh"
fi

# Desktop file and icons
cp -- "$DESKTOP_SRC" "$APP_DIR/usr/share/applications/$(basename -- "$DESKTOP_SRC")"
cp -- "$DESKTOP_SRC" "$APP_DIR/$(basename -- "$DESKTOP_SRC")"
chmod 644 "$APP_DIR/usr/share/applications/$(basename -- "$DESKTOP_SRC")" \
    "$APP_DIR/$(basename -- "$DESKTOP_SRC")"

cp -a -- "$REPO_ROOT/data/icons/hicolor" "$APP_DIR/usr/share/icons/hicolor"
cp -- "$ICON_SRC" "$APP_DIR/dev.hpsy.DualSense.png"
chmod 644 -- "$APP_DIR/dev.hpsy.DualSense.png"
ln -s -- dev.hpsy.DualSense.png "$APP_DIR/.DirIcon"

if [ -d /usr/share/icons/Adwaita ]; then
    cp -a -- /usr/share/icons/Adwaita "$APP_DIR/usr/share/icons/Adwaita"
else
    warn "未找到 /usr/share/icons/Adwaita，跳过图标主题兜底复制。"
fi

# Python runtime executable
cp -L -- "$PYTHON_BIN" "$APP_DIR/usr/bin/python$PY_VER"
chmod 755 -- "$APP_DIR/usr/bin/python$PY_VER"
ln -s -- "python$PY_VER" "$APP_DIR/usr/bin/python3"
ln -s -- "python$PY_VER" "$APP_DIR/usr/bin/python"

# Python standard library (without tests, GUIs, ensurepip, site-packages, caches)
(
    cd -- "$STDLIB_DIR"
    tar --exclude='./test' --exclude='./idlelib' --exclude='./tkinter' \
        --exclude='./turtledemo' --exclude='./ensurepip' --exclude='./lib2to3' \
        --exclude='./lib-dynload/_tkinter*' --exclude='./site-packages' \
        --exclude='./__pycache__' --exclude='./config-*' \
        --exclude='__pycache__' --exclude='*.pyc' --exclude='*.pyo' \
        -cf - .
) | tar -C "$APP_DIR/usr/lib/python$PY_VER" -xf -

DEST_SITE="$APP_DIR/usr/lib/python$PY_VER/site-packages"
mkdir -p -- "$DEST_SITE"
copy_pkg() {
    local src="$1"
    local name
    name="$(basename -- "$src")"
    (
        cd -- "$(dirname -- "$src")"
        tar --exclude='__pycache__' --exclude='*.pyc' --exclude='*.pyo' \
            --exclude='tests' -cf - "$name"
    ) | tar -C "$DEST_SITE" -xf -
}

copy_pkg "$GI_SRC"
copy_pkg "$NUMPY_SRC"
copy_pkg "$SCIPY_SRC"
[ -z "$NUMPY_LIBS_SRC" ] || copy_pkg "$NUMPY_LIBS_SRC"
[ -z "$SCIPY_LIBS_SRC" ] || copy_pkg "$SCIPY_LIBS_SRC"

find "$APP_DIR/usr/lib/python$PY_VER" -type d -name '__pycache__' -prune -exec rm -rf -- {} +
find "$APP_DIR/usr/lib/python$PY_VER" -type f \( -name '*.pyc' -o -name '*.pyo' \) -delete

# GI typelibs
for f in "$TYPELIB_DIR"/*.typelib; do
    [ -e "$f" ] || continue
    cp -L -- "$f" "$APP_DIR/usr/lib/girepository-1.0/"
done

# GSettings schemas
mkdir -p -- "$APP_DIR/usr/share/glib-2.0/schemas"
cp -a -- "$SCHEMAS_DIR"/. "$APP_DIR/usr/share/glib-2.0/schemas/"
if command -v glib-compile-schemas >/dev/null 2>&1; then
    glib-compile-schemas "$APP_DIR/usr/share/glib-2.0/schemas"
else
    warn "未找到 glib-compile-schemas；保留从宿主复制的 gschemas.compiled。"
fi

# gdk-pixbuf loaders and cache (with @APPDIR@ placeholder)
GDK_PIXBUF_DST_DIR="$APP_DIR/usr/lib/gdk-pixbuf-2.0/2.10.0"
GDK_LOADERS_DST="$GDK_PIXBUF_DST_DIR/loaders"
GDK_CACHE_DST="$GDK_PIXBUF_DST_DIR/loaders.cache"
mkdir -p -- "$GDK_LOADERS_DST"
if [ -n "$LOADERS_SRC" ]; then
    for f in "$LOADERS_SRC"/*.so; do
        [ -e "$f" ] || continue
        cp -L -- "$f" "$GDK_LOADERS_DST/"
    done
    if ! "$GDK_QUERY_LOADERS" "$GDK_LOADERS_DST"/*.so > "$GDK_CACHE_DST.tmp" 2>/dev/null; then
        rm -f -- "$GDK_CACHE_DST.tmp"
        die "gdk-pixbuf-query-loaders 运行失败（加载器目录: $GDK_LOADERS_DST）。请检查 gdk-pixbuf 安装，或手动安装依赖后重试。"
    fi
    if ! (
        unset PYTHONHOME PYTHONPATH PYTHONSTARTUP
        "$PYTHON_BIN" -s - "$GDK_CACHE_DST.tmp" "$GDK_CACHE_DST" "$APP_DIR" <<'PY_LITERAL_REPLACE'
import os
import sys

src, dst, prefix = sys.argv[1], sys.argv[2], sys.argv[3]
with open(src, "rb") as f:
    data = f.read()
with open(dst, "wb") as f:
    f.write(data.replace(os.fsencode(prefix), b"@APPDIR@"))
PY_LITERAL_REPLACE
    ); then
        rm -f -- "$GDK_CACHE_DST.tmp"
        die "替换 loaders.cache 中的构建路径失败（$GDK_CACHE_DST.tmp）"
    fi
    rm -f -- "$GDK_CACHE_DST.tmp"
else
    cat > "$GDK_CACHE_DST" <<'EOF'
# GdkPixbuf Image Loader Modules file
# Automatically generated by tools/build_appimage.sh
# No external loader modules were found on the build host; built-in loaders
# are used.  @APPDIR@ is replaced at runtime by AppRun.
#
# LoaderDir = @APPDIR@/usr/lib/gdk-pixbuf-2.0/2.10.0/loaders
EOF
fi

# ---------------------------------------------------------------------------
# Shared library closure
# ---------------------------------------------------------------------------
LIBS_DIR="$APP_DIR/usr/lib"
mkdir -p -- "$LIBS_DIR"

is_excluded_lib() {
    local base="$1"
    case "$base" in
        ld-linux*|ld.so|ld-musl*)
            return 0 ;;
        libc.so.*|libm.so.*|libdl.so.*|libpthread.so.*|librt.so.*|\
        libresolv.so.*|libnsl.so.*|libutil.so.*|libanl.so.*|libcrypt.so.*|\
        libmvec.so.*|libnss_*.so.*)
            return 0 ;;
        libGL.so.*|libGLX*.so.*|libGLdispatch*.so.*|libEGL*.so.*|\
        libGLES*.so.*|libOpenGL*.so.*|libglapi*.so.*|libdrm*.so.*|\
        libgbm*.so.*|libvulkan*.so.*|libnvidia*.so.*|libcuda*.so.*)
            return 0 ;;
    esac
    return 1
}

declare -a QUEUE=()
declare -A QUEUED=()
enqueue_target() {
    local p="$1"
    [ -f "$p" ] || return 0
    [ -n "${QUEUED[$p]+x}" ] && return 0
    QUEUED[$p]=1
    QUEUE+=("$p")
}

copy_seed_lib() {
    local src="$1" name="$2"
    local base
    base="$(basename -- "$name")"
    if is_excluded_lib "$base"; then
        return 0
    fi
    cp -L -- "$src" "$LIBS_DIR/$base"
    enqueue_target "$LIBS_DIR/$base"
}

copy_seed_lib "$GTK_LIB" "libgtk-4.so.1"
copy_seed_lib "$ADW_LIB" "libadwaita-1.so.0"
copy_seed_lib "$GDK_PIX_LIB" "libgdk_pixbuf-2.0.so.0"
if [ -n "$RSVG_LIB" ]; then
    copy_seed_lib "$RSVG_LIB" "librsvg-2.so.2"
fi
if [ -n "$RNNOISE_LIB" ]; then
    # Copy explicitly under the SONAME the application loads; LD_LIBRARY_PATH
    # and DS5_LIB_DIR both point at usr/lib.
    cp -L -- "$RNNOISE_LIB" "$LIBS_DIR/librnnoise.so.0"
    enqueue_target "$LIBS_DIR/librnnoise.so.0"
fi
if [ -n "$OPUS_LIB" ]; then
    # btcodec.py loads libopus via ctypes.CDLL('libopus.so.0'), so it is not
    # discovered by ldd; package it explicitly under its SONAME.
    cp -L -- "$OPUS_LIB" "$LIBS_DIR/libopus.so.0"
    enqueue_target "$LIBS_DIR/libopus.so.0"
fi

# Seed the Python executable, all bundled Python extensions, and loaders.
enqueue_target "$APP_DIR/usr/bin/python$PY_VER"
while IFS= read -r -d '' f; do
    enqueue_target "$f"
done < <(find "$APP_DIR/usr/lib/python$PY_VER" \( -type f -o -type l \) \
    \( -name '*.so' -o -name '*.so.*' \) -print0)
while IFS= read -r -d '' f; do
    enqueue_target "$f"
done < <(find "$GDK_LOADERS_DST" \( -type f -o -type l \) -name '*.so' -print0)

MISSING_LIB_DEPS=0
process_target() {
    local target="$1" line libname resolved base dest
    while IFS= read -r line; do
        [ -n "$line" ] || continue
        libname=""
        if [[ "$line" =~ ^[[:space:]]*([^[:space:]]+)[[:space:]]*=\>[[:space:]]+(.*)$ ]]; then
            libname="${BASH_REMATCH[1]}"
            resolved="${BASH_REMATCH[2]}"
            resolved="${resolved%% (*}"
        elif [[ "$line" =~ ^[[:space:]]*(/[^[:space:]]+)[[:space:]]*\(0x ]]; then
            resolved="${BASH_REMATCH[1]}"
            libname="$(basename -- "$resolved")"
        else
            continue
        fi
        while [[ "$resolved" == *[[:space:]] ]]; do
            resolved="${resolved%?}"
        done
        if [[ "$resolved" != /* ]]; then
            if [[ "$resolved" == not\ found* ]] && ! is_excluded_lib "$libname"; then
                warn "未找到动态库依赖: $libname（被 $(basename -- "$target") 需要）"
                MISSING_LIB_DEPS=1
            fi
            continue
        fi
        base="$(basename -- "$resolved")"
        if is_excluded_lib "$base"; then
            continue
        fi
        case "$resolved" in
            "$APP_DIR"/*)
                continue ;;
        esac
        if [ ! -e "$resolved" ]; then
            if ! is_excluded_lib "$base"; then
                warn "动态库依赖路径不存在: $resolved"
                MISSING_LIB_DEPS=1
            fi
            continue
        fi
        dest="$LIBS_DIR/$base"
        if [ ! -e "$dest" ]; then
            cp -L -- "$resolved" "$dest"
        fi
        enqueue_target "$dest"
    done < <(ldd "$target" 2>/dev/null || true)
}

idx=0
while [ "$idx" -lt "${#QUEUE[@]}" ]; do
    target="${QUEUE[$idx]}"
    idx=$((idx + 1))
    process_target "$target"
done

if [ "$MISSING_LIB_DEPS" -ne 0 ]; then
    die "动态库闭包中存在未找到的依赖（见上方警告）。请手动安装缺失的系统库后重试；本脚本不会自动安装。"
fi

# ---------------------------------------------------------------------------
# AppRun
# ---------------------------------------------------------------------------
cat > "$APP_DIR/AppRun" <<'APPRUN_EOF'
#!/bin/sh
set -eu
HERE="$(dirname "$(readlink -f "$0")")"

export LD_LIBRARY_PATH="$HERE/usr/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
export GI_TYPELIB_PATH="$HERE/usr/lib/girepository-1.0"
export GSETTINGS_SCHEMA_DIR="$HERE/usr/share/glib-2.0/schemas"
export XDG_DATA_DIRS="$HERE/usr/share:${XDG_DATA_DIRS:-/usr/local/share:/usr/share}"
export DS5_LIB_DIR="$HERE/usr/lib"
export PYTHONHOME="$HERE/usr"
export PYTHONPATH="$HERE/usr/share/dualsense-linux:$HERE/usr/lib/python__PY_VER__/site-packages"
export PYTHONDONTWRITEBYTECODE=1
# Python >= 3.11 honours PYTHONSAFEPATH; older versions ignore it.
export PYTHONSAFEPATH=1

# The AppImage mount path changes on every launch, so materialize the
# gdk-pixbuf loader cache with @APPDIR@ substituted.  Prefer a stable,
# reusable file inside the user's private XDG_RUNTIME_DIR, written atomically
# (temporary file + mv, mode 0600).  Without a usable XDG_RUNTIME_DIR, fall
# back to a unique mktemp file; if mktemp is unavailable/fails, leave
# GDK_PIXBUF_MODULE_FILE unset instead of using a predictable /tmp path.
CACHE_SRC="$HERE/usr/lib/gdk-pixbuf-2.0/2.10.0/loaders.cache"
# Ensure a caller-provided module cache cannot override the bundled loaders.
unset GDK_PIXBUF_MODULE_FILE
if [ -f "$CACHE_SRC" ]; then
    CACHE_READY=0
    render_cache() {
        HERE_ESCAPED="$(printf '%s' "$HERE" | sed 's/[\\&|]/\\&/g')"
        sed "s|@APPDIR@|$HERE_ESCAPED|g" "$CACHE_SRC" > "$1" 2>/dev/null
    }
    if command -v mktemp >/dev/null 2>&1; then
        if [ -n "${XDG_RUNTIME_DIR:-}" ] && [ -d "$XDG_RUNTIME_DIR" ] && [ -w "$XDG_RUNTIME_DIR" ]; then
            CACHE_TMP="$(umask 077; mktemp "$XDG_RUNTIME_DIR/dualsense-linux-pixbuf.XXXXXX" 2>/dev/null || true)"
            if [ -n "$CACHE_TMP" ] && render_cache "$CACHE_TMP"; then
                if mv -f "$CACHE_TMP" "$XDG_RUNTIME_DIR/dualsense-linux-pixbuf.cache" 2>/dev/null; then
                    export GDK_PIXBUF_MODULE_FILE="$XDG_RUNTIME_DIR/dualsense-linux-pixbuf.cache"
                    CACHE_READY=1
                else
                    rm -f "$CACHE_TMP" 2>/dev/null || true
                fi
            elif [ -n "$CACHE_TMP" ]; then
                rm -f "$CACHE_TMP" 2>/dev/null || true
            fi
        fi
        if [ "$CACHE_READY" -eq 0 ]; then
            CACHE_TMP="$(umask 077; mktemp "${TMPDIR:-/tmp}/dualsense-linux-pixbuf.XXXXXX" 2>/dev/null || true)"
            if [ -n "$CACHE_TMP" ] && render_cache "$CACHE_TMP"; then
                export GDK_PIXBUF_MODULE_FILE="$CACHE_TMP"
            elif [ -n "$CACHE_TMP" ]; then
                rm -f "$CACHE_TMP" 2>/dev/null || true
            fi
        fi
    fi
fi

# Always run from the AppDir root so the caller's working directory (e.g. a
# source checkout containing ui/ and ds5/) cannot shadow the bundled modules.
cd "$HERE"
exec "$HERE/usr/bin/python__PY_VER__" -s -m ui.app "$@"
APPRUN_EOF
sed -i "s|__PY_VER__|$PY_VER|g" "$APP_DIR/AppRun"
chmod 755 -- "$APP_DIR/AppRun"

# ---------------------------------------------------------------------------
# Final sanity checks
# ---------------------------------------------------------------------------
[ -x "$APP_DIR/AppRun" ] || die "AppRun 生成失败"
[ -x "$APP_DIR/usr/bin/python$PY_VER" ] || die "Python 可执行文件缺失"
[ -f "$APP_DIR/usr/lib/python$PY_VER/os.py" ] || die "Python 标准库未复制完整"
[ -f "$APP_DATA_ROOT/ui/app.py" ] || die "应用代码未复制完整"
[ -f "$APP_DIR/dev.hpsy.DualSense.png" ] || die "根目录图标缺失"

# ---------------------------------------------------------------------------
# Runtime import self-check inside AppDir (AppRun-equivalent environment)
# ---------------------------------------------------------------------------
info "执行 AppDir 运行时自检..."
if ! (
    cd -- "$APP_DIR"
    unset PYTHONSTARTUP GDK_PIXBUF_MODULE_FILE
    export LD_LIBRARY_PATH="$APP_DIR/usr/lib"
    export GI_TYPELIB_PATH="$APP_DIR/usr/lib/girepository-1.0"
    export GSETTINGS_SCHEMA_DIR="$APP_DIR/usr/share/glib-2.0/schemas"
    export XDG_DATA_DIRS="$APP_DIR/usr/share:${XDG_DATA_DIRS:-/usr/local/share:/usr/share}"
    export DS5_LIB_DIR="$APP_DIR/usr/lib"
    export PYTHONHOME="$APP_DIR/usr"
    export PYTHONPATH="$APP_DIR/usr/share/dualsense-linux:$APP_DIR/usr/lib/python$PY_VER/site-packages"
    export PYTHONDONTWRITEBYTECODE=1
    export PYTHONSAFEPATH=1
    "$APP_DIR/usr/bin/python$PY_VER" -s - "$APP_DIR" <<'PY_SELFCHECK'
import ctypes
import os
import sys

app_dir = os.path.realpath(sys.argv[1])


def under_appdir(path):
    if not path:
        return False
    path = os.path.realpath(path)
    return path == app_dir or path.startswith(app_dir + os.sep)


import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
gi.require_version('GdkPixbuf', '2.0')
from gi.repository import Gtk, Adw, GdkPixbuf
import numpy
import scipy
import ui
from ui import app, tray
from ds5 import rnnoise

mods = {
    'ui': ui,
    'ui.app': app,
    'ui.tray': tray,
    'gi': gi,
    'numpy': numpy,
    'scipy': scipy,
    'ds5.rnnoise': rnnoise,
}
bad = []
for name, mod in mods.items():
    path = getattr(mod, '__file__', None)
    if not under_appdir(path):
        bad.append('%s: %r' % (name, path))
if bad:
    raise SystemExit('运行时自检失败: 以下模块未从 AppDir 加载: ' + ', '.join(bad))

format_names = set()
for fmt in GdkPixbuf.Pixbuf.get_formats():
    try:
        name = fmt.get_name()
    except Exception:
        name = ''
    if name:
        format_names.add(name.lower())
if 'png' not in format_names:
    raise SystemExit('运行时自检失败: GdkPixbuf 未报告 png 格式，已加载格式: '
                     + ', '.join(sorted(format_names)))

png_path = os.path.join(app_dir, 'dev.hpsy.DualSense.png')
if not os.path.isfile(png_path):
    raise SystemExit('运行时自检失败: 缺少 PNG 图标: ' + png_path)
try:
    pixbuf = GdkPixbuf.Pixbuf.new_from_file(png_path)
except Exception as exc:
    raise SystemExit('运行时自检失败: GdkPixbuf 无法加载 PNG %s: %s'
                     % (png_path, exc))
if pixbuf is None or pixbuf.get_width() <= 0 or pixbuf.get_height() <= 0:
    raise SystemExit('运行时自检失败: GdkPixbuf 加载 PNG 结果无效: ' + png_path)
print('自检: 模块均从 AppDir 加载，GdkPixbuf 支持 png 且可加载 PNG 图标')

lib_dir = os.path.join(app_dir, 'usr', 'lib')
rnnoise_bundled = os.path.isfile(os.path.join(lib_dir, 'librnnoise.so.0'))
rnnoise_ok = bool(rnnoise.is_available())
if rnnoise_bundled:
    if not rnnoise_ok:
        raise SystemExit('运行时自检失败: 已打包 librnnoise.so.0 但无法加载: '
                         + (rnnoise.load_error() or '未知错误'))
    print('自检: librnnoise.so.0 已打包并可加载')
elif rnnoise_ok:
    print('自检: 未打包 librnnoise.so.0（当前宿主提供）')
else:
    print('自检: 未打包 librnnoise.so.0，当前宿主也不可用: '
          + (rnnoise.load_error() or '未知错误'))

opus_bundled = os.path.isfile(os.path.join(lib_dir, 'libopus.so.0'))
if opus_bundled:
    try:
        ctypes.CDLL('libopus.so.0')
    except OSError as exc:
        raise SystemExit('运行时自检失败: 已打包 libopus.so.0 但无法加载: %s'
                         % exc)
    print('自检: libopus.so.0 已打包并可加载')
else:
    print('自检: 未打包 libopus.so.0（蓝牙桥接 Opus 功能需宿主提供或重新在装有 libopus 的机器构建）')
PY_SELFCHECK
); then
    die "AppDir 运行时自检失败（见上方错误）。请确认构建机已安装 GTK4/libadwaita/PyGObject/numpy/scipy，且这些 Python 包来自 Python $PY_VER 的 site-packages，然后重试。"
fi
info "AppDir 运行时自检通过"

info "AppDir 已生成: $APP_DIR"
info "AppDir 大小: $(du -sh -- "$APP_DIR" | awk '{print $1}')"
if [ "$USE_APPIMAGETOOL" -eq 0 ]; then
    info "已跳过 AppImage 打包（--appdir-only）。可直接运行: $APP_DIR/AppRun"
    exit 0
fi

mkdir -p -- "$(dirname -- "$OUTPUT")"
info "使用 appimagetool 生成 AppImage: $OUTPUT"
if ! ARCH="$APP_ARCH" "$APPIMAGETOOL_CMD" "$APP_DIR" "$OUTPUT"; then
    die "appimagetool 运行失败；请检查 appimagetool 安装与 FUSE/runtime 配置后重试（本脚本不会自动下载任何内容）。"
fi
info "AppImage 已生成: $OUTPUT"
info "AppImage 大小: $(du -h -- "$OUTPUT" | awk '{print $1}')"
