#!/usr/bin/env bash
# Build a self-contained AppDir (and optionally an AppImage) for DualSense Linux.
# After generating the AppDir the script runs runtime/library/tool self-checks
# and a glibc symbol-version baseline scan before reporting success.
#
# This script never downloads or installs external tools/dependencies.  It only
# uses what is already installed on the build machine and prints manual install
# hints when something is missing.
set -euo pipefail
umask 022

SCRIPT_DIR="$(cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd -P)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd -P)"
BUILD_DIR="$REPO_ROOT/build"
APP_DIR="$BUILD_DIR/AppDir"
APP_DATA_ROOT="$APP_DIR/usr/share/dualsense-linux"
AUDIO_TOOLS_EXEC_DIR="$APP_DIR/usr/libexec/dualsense-linux/audio-tools"
VERSION_FILE="$REPO_ROOT/VERSION"
BASELINE_GLIBC="2.35"

usage() {
    cat <<'EOF'
用法: tools/build_appimage.sh [--appdir-only] [--release] [output.AppImage]

构建自包含的 build/AppDir，并在需要时用 appimagetool 生成 AppImage。

选项:
  --appdir-only   只构建并验证 build/AppDir（含运行时自检与基线扫描），不调用 appimagetool
  --release       发布模式：等价于设置 DS5_ENFORCE_BASELINE=1
  -h, --help      显示本帮助

环境变量:
  VERSION               构建版本号（默认读取仓库根目录 VERSION 文件，需为非空安全字符）
  APPIMAGETOOL          appimagetool 可执行文件路径或命令名（默认: appimagetool）
  APPIMAGE_RUNTIME      可选的固定 AppImage runtime 文件路径（传给 appimagetool --runtime-file）
  PYTHON                构建时使用的 Python 解释器（默认: /usr/bin/python3）
  DS5_ENFORCE_BASELINE  设为 1 时强制 Ubuntu 22.04 基线（glibc 2.35、Python 3.10），否则构建失败
  DS5_ALLOW_NON_BASELINE_PYTHON
                        设为 1 时允许在发布/基线模式下显式覆盖 Python 3.10 检查（仍强制 glibc 基线）

默认输出: build/DualSense-Linux-<version>-<arch>.AppImage
          （<arch> 由 uname -m 映射为 x86_64 或 aarch64）

注意: 本脚本不会自动下载或安装任何外部依赖/工具；缺少工具或包时会给出提示并退出。
EOF
}

die() { printf '错误: %s\n' "$*" >&2; exit 1; }
warn() { printf '警告: %s\n' "$*" >&2; }
info() { printf '%s\n' "$*"; }

select_candidate_dir() {
    local key="$1"
    shift
    local d
    for d in "$@"; do
        [ -n "$d" ] || continue
        [ -d "$d" ] || continue
        if [ -n "$(find "$d" -maxdepth 2 \( -type f -o -type l \) \
                -name "$key" -print -quit 2>/dev/null || true)" ]; then
            printf '%s\n' "$d"
            return 0
        fi
    done
    return 1
}

validate_version() {
    local value="$1"
    [ -n "$value" ] || die "构建版本为空；请检查仓库 VERSION 文件或 VERSION 环境变量"
    # Whole-string whitelist: rejects embedded newlines/CR, shell/sed
    # metacharacters, leading punctuation and '..' components in one match.
    case "$value" in
        ''|[!0-9A-Za-z]*|*[!0-9A-Za-z._+-]*|*..*)
            die "构建版本包含不安全字符: '$value'（仅允许字母、数字、. _ + -，必须以字母或数字开头，且不能包含 '..'）"
            ;;
    esac
}

resolve_version() {
    local value
    if [ "${VERSION+x}" = "x" ]; then
        value="$VERSION"
    elif [ -f "$VERSION_FILE" ]; then
        value="$(<"$VERSION_FILE")"
    else
        die "缺少 VERSION 文件: $VERSION_FILE（或通过 VERSION=<版本> 环境变量指定）"
    fi
    validate_version "$value"
    printf '%s\n' "$value"
}

ENFORCE_BASELINE="${DS5_ENFORCE_BASELINE:-0}"
case "$ENFORCE_BASELINE" in
    1|true|TRUE|yes|YES) ENFORCE_BASELINE=1 ;;
    *) ENFORCE_BASELINE=0 ;;
esac
ALLOW_NON_BASELINE_PYTHON="${DS5_ALLOW_NON_BASELINE_PYTHON:-0}"
case "$ALLOW_NON_BASELINE_PYTHON" in
    1|true|TRUE|yes|YES) ALLOW_NON_BASELINE_PYTHON=1 ;;
    *) ALLOW_NON_BASELINE_PYTHON=0 ;;
esac

USE_APPIMAGETOOL=1
OUTPUT=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --appdir-only)
            USE_APPIMAGETOOL=0
            shift
            ;;
        --release)
            ENFORCE_BASELINE=1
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
BUILD_VERSION="$(resolve_version)"
if [ -z "$OUTPUT" ]; then
    OUTPUT="$BUILD_DIR/DualSense-Linux-${BUILD_VERSION}-${APP_ARCH}.AppImage"
fi

# ---------------------------------------------------------------------------
# appimagetool and mksquashfs checks (skipped for --appdir-only)
# ---------------------------------------------------------------------------
APPIMAGETOOL_CMD=""
APPIMAGE_RUNTIME_FILE="${APPIMAGE_RUNTIME:-}"
if [ "$USE_APPIMAGETOOL" -eq 1 ]; then
    if [ -n "$APPIMAGE_RUNTIME_FILE" ]; then
        if [ ! -f "$APPIMAGE_RUNTIME_FILE" ] || [ ! -r "$APPIMAGE_RUNTIME_FILE" ] || [ -d "$APPIMAGE_RUNTIME_FILE" ]; then
            die "APPIMAGE_RUNTIME 不是可读的普通文件: $APPIMAGE_RUNTIME_FILE"
        fi
    fi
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
    if ! command -v mksquashfs >/dev/null 2>&1; then
        cat >&2 <<'EOF'
错误: 未找到 mksquashfs，无法生成 AppImage（appimagetool 需要 squashfs-tools）。
本脚本不会自动安装任何软件包，请手动安装后重试：
  Arch Linux:     sudo pacman -S squashfs-tools
  Debian/Ubuntu:  sudo apt install squashfs-tools
  Fedora:         sudo dnf install squashfs-tools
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
           du grep sort tail head awk mktemp ldd; do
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

if [ "$ENFORCE_BASELINE" -eq 1 ] && [ "$PY_VER" != "3.10" ] \
        && [ "$ALLOW_NON_BASELINE_PYTHON" -ne 1 ]; then
    die "Python 基线检查失败: 发布模式要求打包 Python 3.10（Ubuntu 22.04 基线），当前为 Python ${PY_VER}。请使用 /usr/bin/python3（3.10）构建；如确需使用其他版本，请显式设置 DS5_ALLOW_NON_BASELINE_PYTHON=1 覆盖。"
fi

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
PLATLIBDIR="$(py_eval "$PYTHON_BIN" 'import sysconfig; print(sysconfig.get_config_var("platlibdir") or "")' || true)"
case "$PLATLIBDIR" in
    '') PLATLIBDIR="lib" ;;
    */*|*..*|*[!A-Za-z0-9._-]*)
        die "无法使用异常的 Python platlibdir 值: '$PLATLIBDIR'" ;;
esac
PYTHON_LIB_REL="usr/${PLATLIBDIR}/python${PY_VER}"
PYTHON_LIB_DST="$APP_DIR/$PYTHON_LIB_REL"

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
ASOUND_LIB="$(find_library_file libasound.so.2 || true)"
RNNOISE_LIB="$(find_library_file librnnoise.so.0 || true)"
if [ -z "$RNNOISE_LIB" ]; then
    RNNOISE_LIB="$(find_library_file librnnoise.so || true)"
fi
OPUS_LIB="$(find_library_file libopus.so.0 || true)"
if [ -z "$OPUS_LIB" ]; then
    OPUS_LIB="$(find_library_file libopus.so || true)"
fi

elf_soname() {
    local path="$1" name=""
    if command -v readelf >/dev/null 2>&1; then
        name="$(readelf -d -- "$path" 2>/dev/null \
            | sed -n 's/.*(SONAME).*Library soname: \[\(.*\)\].*/\1/p' \
            | head -n 1 || true)"
    fi
    case "$name" in
        ''|*/*|*..*|*[!A-Za-z0-9._+-]*) name="$(basename -- "$path")" ;;
    esac
    printf '%s\n' "$name"
}

RNNOISE_DEST=""
if [ -n "$RNNOISE_LIB" ]; then
    RNNOISE_DEST="$(elf_soname "$RNNOISE_LIB")"
fi

# External audio CLI tools to bundle (with shell wrappers in usr/bin).
AUDIO_TOOLS_REQUIRED=(pactl parec pacat)
AUDIO_TOOLS_OPTIONAL=(pw-cli pw-dump pw-cat)
AUDIO_TOOLS_ALL=("${AUDIO_TOOLS_REQUIRED[@]}" "${AUDIO_TOOLS_OPTIONAL[@]}")
declare -A AUDIO_TOOL_SRC=()
declare -a AUDIO_TOOLS_PACKAGED=()
declare -a AUDIO_TOOLS_MISSING_REQUIRED=()
declare -a AUDIO_TOOLS_MISSING_OPTIONAL=()

find_host_audio_tool() {
    local name="$1" p real dir
    for dir in "" /usr/bin /usr/sbin /bin /sbin /usr/local/bin /usr/local/sbin; do
        if [ -n "$dir" ]; then
            p="$dir/$name"
            [ -x "$p" ] && [ ! -d "$p" ] || continue
        else
            p="$(command -v -- "$name" 2>/dev/null || true)"
            [ -n "$p" ] && [ -x "$p" ] && [ ! -d "$p" ] || continue
        fi
        real="$(readlink -f -- "$p" 2>/dev/null || true)"
        [ -n "$real" ] && [ -f "$real" ] && [ -x "$real" ] || continue
        case "$real" in
            "$APP_DIR"/*|"$BUILD_DIR"/*)
                continue
                ;;
        esac
        printf '%s\n' "$real"
        return 0
    done
    return 1
}

for tool in "${AUDIO_TOOLS_ALL[@]}"; do
    if src="$(find_host_audio_tool "$tool")"; then
        AUDIO_TOOL_SRC[$tool]="$src"
        AUDIO_TOOLS_PACKAGED+=("$tool")
    else
        case " ${AUDIO_TOOLS_REQUIRED[*]} " in
            *" $tool "*) AUDIO_TOOLS_MISSING_REQUIRED+=("$tool") ;;
            *) AUDIO_TOOLS_MISSING_OPTIONAL+=("$tool") ;;
        esac
    fi
done

# PipeWire modules, SPA plugins and client configuration needed by packaged
# pw-cli/pw-dump/pw-cat on hosts without a matching PipeWire installation.
declare -a PIPEWIRE_MODULE_CANDIDATES=()
declare -a PIPEWIRE_SPA_CANDIDATES=()
if [ -n "$MULTIARCH" ]; then
    PIPEWIRE_MODULE_CANDIDATES+=("/usr/lib/$MULTIARCH/pipewire-0.3" "/lib/$MULTIARCH/pipewire-0.3")
    PIPEWIRE_SPA_CANDIDATES+=("/usr/lib/$MULTIARCH/spa-0.2" "/lib/$MULTIARCH/spa-0.2")
fi
PIPEWIRE_MODULE_CANDIDATES+=(
    /usr/lib64/pipewire-0.3
    /usr/lib/pipewire-0.3
    "/usr/lib/${RAW_ARCH}-linux-gnu/pipewire-0.3"
    "/lib/${RAW_ARCH}-linux-gnu/pipewire-0.3"
    /usr/local/lib/pipewire-0.3
)
PIPEWIRE_SPA_CANDIDATES+=(
    /usr/lib64/spa-0.2
    /usr/lib/spa-0.2
    "/usr/lib/${RAW_ARCH}-linux-gnu/spa-0.2"
    "/lib/${RAW_ARCH}-linux-gnu/spa-0.2"
    /usr/local/lib/spa-0.2
)
PIPEWIRE_MODULES_SRC="$(select_candidate_dir \
    'libpipewire-module-protocol-native.so' \
    "${PIPEWIRE_MODULE_CANDIDATES[@]}" || true)"
SPA_PLUGINS_SRC="$(select_candidate_dir \
    'libspa-support.so' \
    "${PIPEWIRE_SPA_CANDIDATES[@]}" || true)"
PIPEWIRE_CONFIG_SRC=""
if [ -d /usr/share/pipewire ]; then
    PIPEWIRE_CONFIG_SRC="/usr/share/pipewire"
fi
SPA_SUPPORT_PLUGIN=""
if [ -n "$SPA_PLUGINS_SRC" ]; then
    SPA_SUPPORT_PLUGIN="$(find "$SPA_PLUGINS_SRC" -maxdepth 2 \( -type f -o -type l \) \
        -name 'libspa-support.so' -print -quit 2>/dev/null || true)"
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
if [ -z "$ASOUND_LIB" ]; then
    add_fatal "未找到 libasound.so.2（自包含构建必需）。安装示例: Arch: sudo pacman -S alsa-lib; Debian/Ubuntu: sudo apt install libasound2; Fedora: sudo dnf install alsa-lib"
fi
if [ -z "$OPUS_LIB" ]; then
    add_fatal "未找到 libopus.so.0/libopus.so（自包含构建必需）。安装示例: Arch: sudo pacman -S opus; Debian/Ubuntu: sudo apt install libopus0; Fedora: sudo dnf install opus"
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

if [ "${#AUDIO_TOOLS_MISSING_REQUIRED[@]}" -gt 0 ]; then
    add_fatal "缺少必需音频命令行工具: ${AUDIO_TOOLS_MISSING_REQUIRED[*]}（Pulse 协议主路径会强制打包这些工具）。安装示例: Debian/Ubuntu: sudo apt install pulseaudio-utils; Arch: sudo pacman -S libpulse; Fedora: sudo dnf install pulseaudio-utils"
fi
if [ -z "$PIPEWIRE_MODULES_SRC" ]; then
    warn "未找到包含 libpipewire-module-protocol-native.so 的 PipeWire 模块目录（如 /usr/lib/pipewire-0.3）；AppDir 将不包含原生 PipeWire 客户端模块（仍可使用 Pulse 协议/ALSA 路径）。"
fi
if [ -z "$SPA_PLUGINS_SRC" ]; then
    warn "未找到包含 libspa-support.so 的 PipeWire SPA 插件目录（如 /usr/lib/spa-0.2）；AppDir 将不包含原生 PipeWire 客户端插件。"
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
    cat >&2 <<'EOF'
警告: 未找到 librnnoise.so.0/librnnoise.so；AppDir 将不包含 RNNoise（应用仍可运行，但 RNNoise 降噪不可用）。
如需打包请手动安装对应包后重新构建（本脚本不会自动安装）：
  Arch Linux:     sudo pacman -S rnnoise
  Debian/Ubuntu:  如软件源提供 librnnoise0 可安装（Ubuntu 22.04 官方源无此包，可跳过）
  Fedora:         sudo dnf install rnnoise librnnoise
EOF
else
    info "使用 librnnoise: $RNNOISE_LIB（打包名: $RNNOISE_DEST）"
fi
info "使用 libasound: $ASOUND_LIB"
info "使用 libopus: $OPUS_LIB"
if [ -z "$LOADERS_SRC" ]; then
    info "未找到 gdk-pixbuf 外部 loaders 目录；将生成仅含占位符的空 loaders.cache（使用内置加载器）。"
fi

if [ "${#AUDIO_TOOLS_MISSING_OPTIONAL[@]}" -gt 0 ]; then
    for tool in "${AUDIO_TOOLS_MISSING_OPTIONAL[@]}"; do
        warn "未找到可选音频命令行工具: $tool；AppDir 将不会捆绑该工具（仅影响纯 PipeWire 原生路径）。"
    done
    cat >&2 <<'EOF'
可选音频工具安装示例（安装后重新构建；本脚本不会自动安装）：
  Debian/Ubuntu:  sudo apt install pipewire-bin
  Arch Linux:     sudo pacman -S pipewire-audio
  Fedora:         sudo dnf install pipewire-utils
EOF
fi
info "音频命令行工具: ${AUDIO_TOOLS_PACKAGED[*]}"
info "PipeWire 模块目录: $PIPEWIRE_MODULES_SRC"
info "PipeWire SPA 插件: $SPA_PLUGINS_SRC"
if [ -z "$PIPEWIRE_CONFIG_SRC" ]; then
    warn "未找到 /usr/share/pipewire；AppDir 将不包含 PipeWire 客户端配置目录。"
else
    info "PipeWire 配置: $PIPEWIRE_CONFIG_SRC"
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
mkdir -p -- "$APP_DIR/usr/bin" "$PYTHON_LIB_DST/site-packages" \
    "$APP_DIR/usr/lib/girepository-1.0" "$APP_DIR/usr/share/applications" \
    "$APP_DIR/usr/share/icons" "$APP_DIR/usr/share/doc/dualsense-linux" \
    "$APP_DATA_ROOT" "$AUDIO_TOOLS_EXEC_DIR"

# Bundle PipeWire client modules, SPA plugins and configuration.
if [ -n "$PIPEWIRE_MODULES_SRC" ]; then
    mkdir -p -- "$APP_DIR/usr/lib/pipewire-0.3"
    cp -a -- "$PIPEWIRE_MODULES_SRC/." "$APP_DIR/usr/lib/pipewire-0.3/"
fi
if [ -n "$SPA_PLUGINS_SRC" ]; then
    mkdir -p -- "$APP_DIR/usr/lib/spa-0.2"
    cp -a -- "$SPA_PLUGINS_SRC/." "$APP_DIR/usr/lib/spa-0.2/"
fi
if [ -n "$PIPEWIRE_CONFIG_SRC" ]; then
    mkdir -p -- "$APP_DIR/usr/share/pipewire"
    cp -a -- "$PIPEWIRE_CONFIG_SRC/." "$APP_DIR/usr/share/pipewire/"
fi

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

# Version, build metadata and documentation (tolerant of missing optional docs)
DOCS_DIR="$APP_DIR/usr/share/doc/dualsense-linux"
printf '%s\n' "$BUILD_VERSION" > "$APP_DIR/VERSION"
printf '%s\n' "$BUILD_VERSION" > "$APP_DATA_ROOT/VERSION"
printf '%s\n' "$BUILD_VERSION" > "$DOCS_DIR/VERSION"
cat > "$APP_DATA_ROOT/build-info" <<EOF
VERSION=$BUILD_VERSION
ARCH=$APP_ARCH
PYTHON=$PY_VER
PLATLIBDIR=$PLATLIBDIR
EOF
chmod 644 -- "$APP_DIR/VERSION" "$APP_DATA_ROOT/VERSION" \
    "$DOCS_DIR/VERSION" "$APP_DATA_ROOT/build-info"
for doc_name in LICENSE LICENSE.md COPYING NOTICE NOTICE.md NOTICE.txt \
    THIRD_PARTY_NOTICES THIRD_PARTY_NOTICES.md THIRD_PARTY_NOTICES.txt \
    README README.md CHANGELOG CHANGELOG.md; do
    if [ -f "$REPO_ROOT/$doc_name" ]; then
        cp -- "$REPO_ROOT/$doc_name" "$DOCS_DIR/$doc_name"
        chmod 644 -- "$DOCS_DIR/$doc_name"
    fi
done
if [ -d "$REPO_ROOT/LICENSES" ]; then
    cp -a -- "$REPO_ROOT/LICENSES" "$DOCS_DIR/LICENSES"
fi
if [ -f "$REPO_ROOT/LICENSE" ]; then
    cp -- "$REPO_ROOT/LICENSE" "$APP_DIR/LICENSE"
    chmod 644 -- "$APP_DIR/LICENSE"
fi

# Desktop file and icons
DESKTOP_NAME="$(basename -- "$DESKTOP_SRC")"
cp -- "$DESKTOP_SRC" "$APP_DIR/usr/share/applications/$DESKTOP_NAME"
cp -- "$DESKTOP_SRC" "$APP_DIR/$DESKTOP_NAME"
for desktop_dest in "$APP_DIR/usr/share/applications/$DESKTOP_NAME" "$APP_DIR/$DESKTOP_NAME"; do
    sed -i 's|^Exec[[:space:]]*=.*|Exec=AppRun|' "$desktop_dest"
    grep -qx 'Exec=AppRun' "$desktop_dest" || die "桌面文件 Exec= 改写失败: $desktop_dest"
    chmod 644 -- "$desktop_dest"
done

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

# Bundle external audio CLI tools and create self-locating wrappers.
# Wrappers re-establish LD_LIBRARY_PATH themselves because ds5.audio.host_env()
# strips it before spawning host tools.
for tool in "${AUDIO_TOOLS_PACKAGED[@]}"; do
    src="${AUDIO_TOOL_SRC[$tool]}"
    target="$AUDIO_TOOLS_EXEC_DIR/$tool"
    wrapper="$APP_DIR/usr/bin/$tool"
    if [ -e "$wrapper" ] || [ -L "$wrapper" ]; then
        warn "跳过音频工具 $tool：$wrapper 已存在，不覆盖。"
        continue
    fi
    cp -L -- "$src" "$target"
    chmod 755 -- "$target"
    {
        printf '%s\n' '#!/bin/sh'
        printf '%s\n' '# Bundled audio CLI launcher for DualSense Linux.'
        printf '%s\n' '# Locates the AppDir from this script and restores bundled library lookup'
        printf '%s\n' '# even when the parent cleared LD_LIBRARY_PATH (ds5.audio.host_env).'
        printf '%s\n' 'set -eu'
        printf '%s\n' 'SELF="$0"'
        printf '%s\n' 'if command -v readlink >/dev/null 2>&1; then'
        printf '%s\n' '    RESOLVED="$(readlink -f -- "$SELF" 2>/dev/null || true)"'
        printf '%s\n' '    if [ -n "$RESOLVED" ]; then SELF="$RESOLVED"; fi'
        printf '%s\n' 'fi'
        printf '%s\n' 'BIN_DIR="$(CDPATH= cd -- "$(dirname -- "$SELF")" && pwd -P)" || exit 1'
        printf '%s\n' 'APPDIR="$(CDPATH= cd -- "$BIN_DIR/../.." && pwd -P)" || exit 1'
        printf '%s\n' 'if [ -d "$APPDIR/usr/lib/pipewire-0.3" ]; then'
        printf '%s\n' '    export PIPEWIRE_MODULE_DIR="$APPDIR/usr/lib/pipewire-0.3"'
        printf '%s\n' 'fi'
        printf '%s\n' 'if [ -d "$APPDIR/usr/lib/spa-0.2" ]; then'
        printf '%s\n' '    export SPA_PLUGIN_DIR="$APPDIR/usr/lib/spa-0.2"'
        printf '%s\n' 'fi'
        printf '%s\n' 'if [ -d "$APPDIR/usr/share/pipewire" ]; then'
        printf '%s\n' '    export PIPEWIRE_CONFIG_DIR="$APPDIR/usr/share/pipewire"'
        printf '%s\n' 'fi'
        printf '%s\n' 'export LD_LIBRARY_PATH="$APPDIR/usr/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"'
        printf 'exec "$APPDIR/usr/libexec/dualsense-linux/audio-tools/%s" "$@"\n' "$tool"
    } > "$wrapper"
    chmod 755 -- "$wrapper"
done

# Python standard library (without tests, GUIs, ensurepip, site-packages, caches)
(
    cd -- "$STDLIB_DIR"
    tar --exclude='./test' --exclude='./idlelib' --exclude='./tkinter' \
        --exclude='./turtledemo' --exclude='./ensurepip' --exclude='./lib2to3' \
        --exclude='./lib-dynload/_tkinter*' --exclude='./site-packages' \
        --exclude='./__pycache__' --exclude='./config-*' \
        --exclude='__pycache__' --exclude='*.pyc' --exclude='*.pyo' \
        -cf - .
) | tar -C "$PYTHON_LIB_DST" -xf -

DEST_SITE="$PYTHON_LIB_DST/site-packages"
mkdir -p -- "$DEST_SITE"

# Some distro Python packages ship internal symlinks pointing at files from
# other packages (Ubuntu 22.04 python3-scipy: scipy/_lib/decorator.py ->
# ../../decorator.py from python3-decorator).  Copying only the package
# directory leaves those links dangling in the AppDir, so importing
# scipy.signal fails with ModuleNotFoundError.  Replace each dangling link
# whose source target exists with a real copy of the target.
fix_dangling_symlinks() {
    local src="$1" dst="$2"
    local link rel target resolved site_real
    src="$(readlink -f -- "$src" 2>/dev/null || printf '%s' "$src")"
    [ -d "$src" ] && [ -d "$dst" ] || return 0
    site_real="$(readlink -f -- "$DEST_SITE" 2>/dev/null || printf '%s' "$DEST_SITE")"
    while IFS= read -r -d '' link; do
        rel="${link#"$src"/}"
        case "$rel" in
            "$link"|''|/*|..|../*|*/..|*/../*) continue ;;
        esac
        if [ -L "$dst/$rel" ]; then
            if [ -e "$dst/$rel" ]; then
                resolved="$(readlink -f -- "$dst/$rel" 2>/dev/null || true)"
                case "$resolved" in
                    "$site_real"/*) continue ;;
                esac
            fi
        elif [ -e "$dst/$rel" ]; then
            continue
        fi
        target="$(readlink -f -- "$link" 2>/dev/null || true)"
        [ -n "$target" ] && [ -e "$target" ] || continue
        mkdir -p -- "$(dirname -- "$dst/$rel")"
        rm -f -- "$dst/$rel"
        if [ -d "$target" ]; then
            cp -aL -- "$link" "$dst/$rel" || return 1
        else
            cp -L -- "$link" "$dst/$rel" || return 1
        fi
        info "修复悬空符号链接: $dst/$rel <- $link"
    done < <(find "$src" \( -type d \( -name '__pycache__' -o -name 'tests' \) -prune \) \
        -o -type l -print0)
}

copy_pkg() {
    local src="$1"
    local name
    name="$(basename -- "$src")"
    (
        cd -- "$(dirname -- "$src")"
        tar --exclude='__pycache__' --exclude='*.pyc' --exclude='*.pyo' \
            --exclude='tests' -cf - "$name"
    ) | tar -C "$DEST_SITE" -xf -
    fix_dangling_symlinks "$src" "$DEST_SITE/$name"
}

copy_pkg "$GI_SRC"
copy_pkg "$NUMPY_SRC"
copy_pkg "$SCIPY_SRC"
[ -z "$NUMPY_LIBS_SRC" ] || copy_pkg "$NUMPY_LIBS_SRC"
[ -z "$SCIPY_LIBS_SRC" ] || copy_pkg "$SCIPY_LIBS_SRC"

find "$PYTHON_LIB_DST" -type d -name '__pycache__' -prune -exec rm -rf -- {} +
find "$PYTHON_LIB_DST" -type f \( -name '*.pyc' -o -name '*.pyo' \) -delete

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
copy_seed_lib "$ASOUND_LIB" "libasound.so.2"
copy_seed_lib "$OPUS_LIB" "libopus.so.0"
if [ -n "$RSVG_LIB" ]; then
    copy_seed_lib "$RSVG_LIB" "librsvg-2.so.2"
fi
if [ -n "$RNNOISE_LIB" ]; then
    # Copy under the library's actual SONAME so both ctypes lookup and ldd
    # closure use the runtime name (usually librnnoise.so.0).
    cp -L -- "$RNNOISE_LIB" "$LIBS_DIR/$RNNOISE_DEST"
    enqueue_target "$LIBS_DIR/$RNNOISE_DEST"
fi

# Seed the Python executable, all bundled Python extensions, loaders and
# bundled audio CLI tools.
enqueue_target "$APP_DIR/usr/bin/python$PY_VER"
while IFS= read -r -d '' f; do
    enqueue_target "$f"
done < <(find "$PYTHON_LIB_DST" \( -type f -o -type l \) \
    \( -name '*.so' -o -name '*.so.*' \) -print0)
while IFS= read -r -d '' f; do
    enqueue_target "$f"
done < <(find "$GDK_LOADERS_DST" \( -type f -o -type l \) -name '*.so' -print0)
for pw_so_dir in "$APP_DIR/usr/lib/pipewire-0.3" "$APP_DIR/usr/lib/spa-0.2"; do
    [ -d "$pw_so_dir" ] || continue
    while IFS= read -r -d '' f; do
        enqueue_target "$f"
    done < <(find "$pw_so_dir" \( -type f -o -type l \) -name '*.so' -print0)
done
for tool in "${AUDIO_TOOLS_PACKAGED[@]}"; do
    enqueue_target "$AUDIO_TOOLS_EXEC_DIR/$tool"
done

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

# Preserve APPIMAGE only when the inherited APPDIR is this bundle itself;
# otherwise APPIMAGE leaked from a parent AppImage (e.g. an editor's
# integrated terminal) would make an extracted AppDir look like a real
# AppImage and rewrite desktop entries to the wrong executable.
_INHERITED_APPDIR="${APPDIR:-}"
if [ -n "${APPIMAGE:-}" ] && [ -n "$_INHERITED_APPDIR" ] && \
        [ "$(readlink -f -- "$_INHERITED_APPDIR" 2>/dev/null || true)" = "$HERE" ]; then
    export DS5_APPIMAGE_RUNTIME=1
else
    unset APPIMAGE APPIMAGE_EXTRACT_AND_RUN OWD 2>/dev/null || true
    export DS5_APPIMAGE_RUNTIME=0
fi
unset _INHERITED_APPDIR 2>/dev/null || true
# AppDir location (APPIMAGE preserved only when it matches this bundle).
export APPDIR="$HERE"
export PATH="$HERE/usr/bin:${PATH:-/usr/local/bin:/usr/bin:/bin}"

export LD_LIBRARY_PATH="$HERE/usr/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
export GI_TYPELIB_PATH="$HERE/usr/lib/girepository-1.0"
export GSETTINGS_SCHEMA_DIR="$HERE/usr/share/glib-2.0/schemas"
export XDG_DATA_DIRS="$HERE/usr/share:${XDG_DATA_DIRS:-/usr/local/share:/usr/share}"
export DS5_LIB_DIR="$HERE/usr/lib"
if [ -d "$HERE/usr/lib/pipewire-0.3" ]; then
    export PIPEWIRE_MODULE_DIR="$HERE/usr/lib/pipewire-0.3"
fi
if [ -d "$HERE/usr/lib/spa-0.2" ]; then
    export SPA_PLUGIN_DIR="$HERE/usr/lib/spa-0.2"
fi
if [ -d "$HERE/usr/share/pipewire" ]; then
    export PIPEWIRE_CONFIG_DIR="$HERE/usr/share/pipewire"
fi
export PYTHONHOME="$HERE/usr"
export PYTHONPATH="$HERE/usr/share/dualsense-linux:$HERE/usr/__PLATLIBDIR__/python__PY_VER__/site-packages"
export PYTHONDONTWRITEBYTECODE=1
# Python >= 3.11 honours PYTHONSAFEPATH; older versions ignore it.
export PYTHONSAFEPATH=1

# Clear host GTK/GIO module overrides that can clash with the bundled stack.
# User/session variables (DISPLAY, WAYLAND_DISPLAY, XDG_*, DBUS_*,
# PULSE_SERVER, GTK_THEME, GTK_IM_MODULE, GSETTINGS_BACKEND, ...) are kept.
unset GTK_PATH GTK_MODULES GTK_DATA_PREFIX GTK_EXE_PREFIX \
    GIO_EXTRA_MODULES GIO_MODULE_DIR \
    GDK_PIXBUF_MODULEDIR GDK_PIXBUF_MODULE_FILE 2>/dev/null || true

# CLI modes handled by the launcher itself or delegated to bundled Python.
if [ "$#" -gt 0 ]; then
    case "$1" in
        --version)
            printf 'DualSense Linux %s\n' '__BUILD_VERSION__'
            exit 0
            ;;
        --check)
            shift
            # A real AppImage sets APPIMAGE; an extracted AppDir/tar.gz only
            # has APPDIR.  Report the matching mode label in envcheck.
            if [ -n "${APPIMAGE:-}" ]; then
                CHECK_MODE=appimage
            else
                CHECK_MODE=appdir
            fi
            exec "$HERE/usr/bin/python__PY_VER__" -s -m ds5.envcheck --mode "$CHECK_MODE" "$@"
            ;;
        --setup-root|--uninstall-system)
            exec "$HERE/usr/bin/python__PY_VER__" -s -m ds5.appimage "$@"
            ;;
    esac
fi

# The AppImage mount path changes on every launch, so materialize the
# gdk-pixbuf loader cache with @APPDIR@ substituted.  Prefer a stable,
# reusable file inside the user's private XDG_RUNTIME_DIR, written atomically
# (temporary file + mv, mode 0600).  Without a usable XDG_RUNTIME_DIR, fall
# back to a fixed private per-user directory containing a reusable cache file;
# if mktemp/mkdir is unavailable or fails, leave GDK_PIXBUF_MODULE_FILE unset
# instead of using a predictable shared /tmp path.
CACHE_SRC="$HERE/usr/lib/gdk-pixbuf-2.0/2.10.0/loaders.cache"
if [ -f "$CACHE_SRC" ]; then
    CACHE_READY=0
    render_cache() {
        HERE_ESCAPED="$(printf '%s' "$HERE" | sed 's/[\\&|]/\\&/g')"
        sed "s|@APPDIR@|$HERE_ESCAPED|g" "$CACHE_SRC" > "$1" 2>/dev/null
    }
    runtime_dir_ok() {
        rdir="${1:-}"
        [ -n "$rdir" ] || return 1
        [ -d "$rdir" ] || return 1
        [ ! -L "$rdir" ] || return 1
        [ -w "$rdir" ] || return 1
        # Must be owned by the current user.  -O is supported by bash; fall
        # back to stat for POSIX shells (dash) without -O.
        if ! { [ -O "$rdir" ] 2>/dev/null; }; then
            if [ "$(stat -c %u -- "$rdir" 2>/dev/null || true)" != "$(id -u)" ]; then
                return 1
            fi
        fi
        # Reject any group/other permission bit (mode & 077 != 0).
        command -v find >/dev/null 2>&1 || return 1
        rbad="$(find "$rdir" -maxdepth 0 \( -perm /077 \) -print 2>/dev/null)" || return 1
        [ -z "$rbad" ] || return 1
        return 0
    }
    if command -v mktemp >/dev/null 2>&1; then
        if runtime_dir_ok "${XDG_RUNTIME_DIR:-}"; then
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
            CACHE_BASE="${TMPDIR:-/tmp}"
            CACHE_DIR="$CACHE_BASE/dualsense-linux-pixbuf-$(id -u)"
            if [ ! -e "$CACHE_DIR" ] && [ ! -L "$CACHE_DIR" ]; then
                (umask 077; mkdir -- "$CACHE_DIR" 2>/dev/null) || true
            fi
            if runtime_dir_ok "$CACHE_DIR"; then
                CACHE_TMP="$(umask 077; mktemp "$CACHE_DIR/.dualsense-linux-pixbuf.XXXXXX" 2>/dev/null || true)"
                if [ -n "$CACHE_TMP" ] && render_cache "$CACHE_TMP"; then
                    if mv -f "$CACHE_TMP" "$CACHE_DIR/loaders.cache" 2>/dev/null; then
                        export GDK_PIXBUF_MODULE_FILE="$CACHE_DIR/loaders.cache"
                    else
                        rm -f "$CACHE_TMP" 2>/dev/null || true
                    fi
                elif [ -n "$CACHE_TMP" ]; then
                    rm -f "$CACHE_TMP" 2>/dev/null || true
                fi
            fi
        fi
    fi
fi

# Always run from the AppDir root so the caller's working directory (e.g. a
# source checkout containing ui/ and ds5/) cannot shadow the bundled modules.
cd "$HERE"
exec "$HERE/usr/bin/python__PY_VER__" -s -m ui.app "$@"
APPRUN_EOF
sed -i \
    -e "s|__PY_VER__|$PY_VER|g" \
    -e "s|__PLATLIBDIR__|$PLATLIBDIR|g" \
    -e "s|__BUILD_VERSION__|$BUILD_VERSION|g" \
    "$APP_DIR/AppRun"
chmod 755 -- "$APP_DIR/AppRun"

# ---------------------------------------------------------------------------
# Final sanity checks
# ---------------------------------------------------------------------------
[ -x "$APP_DIR/AppRun" ] || die "AppRun 生成失败"
[ -x "$APP_DIR/usr/bin/python$PY_VER" ] || die "Python 可执行文件缺失"
[ -f "$PYTHON_LIB_DST/os.py" ] || die "Python 标准库未复制完整"
[ -f "$APP_DATA_ROOT/ui/app.py" ] || die "应用代码未复制完整"
[ -f "$APP_DIR/dev.hpsy.DualSense.png" ] || die "根目录图标缺失"
[ -f "$APP_DATA_ROOT/VERSION" ] || die "缺少 usr/share/dualsense-linux/VERSION"
[ -f "$APP_DATA_ROOT/build-info" ] || die "缺少 usr/share/dualsense-linux/build-info"
[ "$(<"$APP_DATA_ROOT/VERSION")" = "$BUILD_VERSION" ] || die "AppDir VERSION 内容不匹配: $BUILD_VERSION"
[ "$(<"$APP_DIR/VERSION")" = "$BUILD_VERSION" ] || die "根目录 VERSION 内容不匹配: $BUILD_VERSION"
grep -Fqx "VERSION=$BUILD_VERSION" "$APP_DATA_ROOT/build-info" || die "build-info 缺少 VERSION=$BUILD_VERSION"
grep -Fqx "ARCH=$APP_ARCH" "$APP_DATA_ROOT/build-info" || die "build-info 缺少 ARCH=$APP_ARCH"
grep -Fqx "PYTHON=$PY_VER" "$APP_DATA_ROOT/build-info" || die "build-info 缺少 PYTHON=$PY_VER"
for desktop_dest in "$APP_DIR/usr/share/applications/$DESKTOP_NAME" "$APP_DIR/$DESKTOP_NAME"; do
    grep -qx 'Exec=AppRun' "$desktop_dest" || die "桌面文件缺少 Exec=AppRun: $desktop_dest"
done
[ -f "$APP_DIR/usr/lib/libasound.so.2" ] || die "缺少必需库: usr/lib/libasound.so.2"
[ -f "$APP_DIR/usr/lib/libopus.so.0" ] || die "缺少必需库: usr/lib/libopus.so.0"
if [ -n "$RNNOISE_LIB" ]; then
    [ -n "$RNNOISE_DEST" ] && [ -f "$APP_DIR/usr/lib/$RNNOISE_DEST" ] || \
        die "已找到 librnnoise 但未打包到 usr/lib/$RNNOISE_DEST"
fi
for tool in "${AUDIO_TOOLS_PACKAGED[@]}"; do
    wrapper="$APP_DIR/usr/bin/$tool"
    target="$AUDIO_TOOLS_EXEC_DIR/$tool"
    [ -x "$wrapper" ] || die "音频工具包装器不可执行: $wrapper"
    [ -x "$target" ] || die "音频工具二进制不可执行: $target"
    if command -v sh >/dev/null 2>&1; then
        sh -n "$wrapper" || die "音频工具包装器语法错误: $wrapper"
    fi
    grep -Fq 'PIPEWIRE_MODULE_DIR=' "$wrapper" || die "音频工具包装器缺少 PIPEWIRE_MODULE_DIR 导出: $wrapper"
    grep -Fq 'SPA_PLUGIN_DIR=' "$wrapper" || die "音频工具包装器缺少 SPA_PLUGIN_DIR 导出: $wrapper"
    grep -Fq 'PIPEWIRE_CONFIG_DIR=' "$wrapper" || die "音频工具包装器缺少 PIPEWIRE_CONFIG_DIR 导出: $wrapper"
    grep -Fq 'LD_LIBRARY_PATH=' "$wrapper" || die "音频工具包装器缺少 LD_LIBRARY_PATH 导出: $wrapper"
done
if [ -d "$APP_DIR/usr/lib/pipewire-0.3" ]; then
    [ -f "$APP_DIR/usr/lib/pipewire-0.3/libpipewire-module-protocol-native.so" ] || \
        die "缺少关键 PipeWire 模块: usr/lib/pipewire-0.3/libpipewire-module-protocol-native.so"
fi
if [ -d "$APP_DIR/usr/lib/spa-0.2" ]; then
    find "$APP_DIR/usr/lib/spa-0.2" -maxdepth 2 -type f -name 'libspa-support.so' -print -quit \
        | grep -q . || die "缺少关键 SPA 插件: usr/lib/spa-0.2/.../libspa-support.so"
fi
if [ -n "$PIPEWIRE_CONFIG_SRC" ]; then
    [ -d "$APP_DIR/usr/share/pipewire" ] || die "缺少 PipeWire 配置目录: usr/share/pipewire"
    if [ -f "$PIPEWIRE_CONFIG_SRC/client.conf" ]; then
        [ -f "$APP_DIR/usr/share/pipewire/client.conf" ] || \
            die "缺少 PipeWire 客户端配置: usr/share/pipewire/client.conf"
    fi
fi

# ---------------------------------------------------------------------------
# Runtime import self-check inside AppDir (AppRun-equivalent environment)
# ---------------------------------------------------------------------------
info "执行 AppDir 运行时自检..."
if ! (
    cd -- "$APP_DIR"
    unset PYTHONSTARTUP GTK_PATH GTK_MODULES GTK_DATA_PREFIX GTK_EXE_PREFIX \
        GIO_EXTRA_MODULES GIO_MODULE_DIR GDK_PIXBUF_MODULEDIR \
        GDK_PIXBUF_MODULE_FILE 2>/dev/null || true
    export APPDIR="$APP_DIR"
    export PATH="$APP_DIR/usr/bin:$PATH"
    export LD_LIBRARY_PATH="$APP_DIR/usr/lib"
    export GI_TYPELIB_PATH="$APP_DIR/usr/lib/girepository-1.0"
    export GSETTINGS_SCHEMA_DIR="$APP_DIR/usr/share/glib-2.0/schemas"
    export XDG_DATA_DIRS="$APP_DIR/usr/share:${XDG_DATA_DIRS:-/usr/local/share:/usr/share}"
    export DS5_LIB_DIR="$APP_DIR/usr/lib"
    export PYTHONHOME="$APP_DIR/usr"
    export PYTHONPATH="$APP_DIR/usr/share/dualsense-linux:$PYTHON_LIB_DST/site-packages"
    export PYTHONDONTWRITEBYTECODE=1
    export PYTHONSAFEPATH=1

    # Render the AppDir loaders.cache exactly like AppRun so the check uses
    # the bundled cache instead of the host's gdk-pixbuf loaders.
    GDK_SELFCHECK_CACHE="$(mktemp "${TMPDIR:-/tmp}/dualsense-pixbuf-selfcheck.XXXXXX")" || exit 1
    trap 'rm -f -- "$GDK_SELFCHECK_CACHE"' EXIT
    GDK_SELFCHECK_CACHE_SRC="$APP_DIR/usr/lib/gdk-pixbuf-2.0/2.10.0/loaders.cache"
    if [ -f "$GDK_SELFCHECK_CACHE_SRC" ]; then
        APP_DIR_SED="$(printf '%s' "$APP_DIR" | sed 's/[\\&|]/\\&/g')"
        if ! sed "s|@APPDIR@|$APP_DIR_SED|g" "$GDK_SELFCHECK_CACHE_SRC" > "$GDK_SELFCHECK_CACHE"; then
            printf '运行时自检失败: 渲染 loaders.cache 失败\n' >&2
            exit 1
        fi
        export GDK_PIXBUF_MODULE_FILE="$GDK_SELFCHECK_CACHE"
    fi
    "$APP_DIR/usr/bin/python$PY_VER" -s - "$APP_DIR" "$GDK_SELFCHECK_CACHE" <<'PY_SELFCHECK'
import ctypes
import os
import re
import sys

app_dir = os.path.realpath(sys.argv[1])


def under_appdir(path):
    if not path:
        return False
    path = os.path.realpath(path)
    return path == app_dir or path.startswith(app_dir + os.sep)


cache_path = sys.argv[2] if len(sys.argv) > 2 else ''
gdk_loaders_dir = os.path.join(
    app_dir, 'usr', 'lib', 'gdk-pixbuf-2.0', '2.10.0', 'loaders')
has_external_loaders = False
if os.path.isdir(gdk_loaders_dir):
    try:
        has_external_loaders = any(
            name.endswith('.so') for name in os.listdir(gdk_loaders_dir))
    except OSError:
        has_external_loaders = False
cache_text = ''
if cache_path and os.path.isfile(cache_path):
    try:
        with open(cache_path, encoding='utf-8', errors='replace') as f:
            cache_text = f.read()
    except OSError as exc:
        raise SystemExit('运行时自检失败: 无法读取渲染后的 loaders.cache: %s' % exc)
loader_dirs = re.findall(
    r'(?im)^\s*(?:#\s*)?LoaderDir\s*=\s*(.+?)\s*$', cache_text)
for loader_dir in loader_dirs:
    if '@APPDIR@' in loader_dir or not under_appdir(loader_dir):
        raise SystemExit('运行时自检失败: loaders.cache 的 LoaderDir 不在 AppDir 内: '
                         + loader_dir)
    if not os.path.isdir(loader_dir):
        raise SystemExit('运行时自检失败: loaders.cache 的 LoaderDir 不存在: '
                         + loader_dir)
loader_modules = re.findall(r'(?m)^"([^"\n]+\.so)"', cache_text)
for module_path in loader_modules:
    if '@APPDIR@' in module_path or not under_appdir(module_path):
        raise SystemExit('运行时自检失败: loaders.cache 的加载器路径不在 AppDir 内: '
                         + module_path)
    if not os.path.isfile(module_path):
        raise SystemExit('运行时自检失败: loaders.cache 的加载器文件不存在: '
                         + module_path)
if has_external_loaders and not loader_modules:
    raise SystemExit('运行时自检失败: AppDir 含 gdk-pixbuf loaders，'
                     '但 loaders.cache 未列出加载器模块')

import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
gi.require_version('GdkPixbuf', '2.0')
from gi.repository import Gtk, Adw, GdkPixbuf
import numpy
import scipy
import scipy.signal
import ui
from ui import app, tray
from ds5 import dsp, event_synth, haptic_mixer, rnnoise

mods = {
    'ui': ui,
    'ui.app': app,
    'ui.tray': tray,
    'gi': gi,
    'numpy': numpy,
    'scipy': scipy,
    'scipy.signal': scipy.signal,
    'ds5.dsp': dsp,
    'ds5.event_synth': event_synth,
    'ds5.haptic_mixer': haptic_mixer,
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
if has_external_loaders:
    cache_note = 'loaders.cache 指向 AppDir 内 %d 个加载器模块' % len(loader_modules)
else:
    cache_note = '无外部 loaders，验证内置 PNG 加载器'
print('自检: 模块均从 AppDir 加载，GdkPixbuf 支持 png 且可加载 PNG 图标（%s）'
      % cache_note)

lib_dir = os.path.join(app_dir, 'usr', 'lib')

required_libs = ('libasound.so.2', 'libopus.so.0')
for libname in required_libs:
    lib_path = os.path.join(lib_dir, libname)
    if not os.path.isfile(lib_path):
        raise SystemExit('运行时自检失败: 缺少必需共享库: ' + lib_path)
    try:
        ctypes.CDLL(lib_path)
        ctypes.CDLL(libname)
    except OSError as exc:
        raise SystemExit('运行时自检失败: 无法加载关键库 %s: %s' % (libname, exc))
print('自检: libasound.so.2 与 libopus.so.0 已打包并可加载')

rnnoise_files = []
if os.path.isdir(lib_dir):
    rnnoise_files = sorted(
        name for name in os.listdir(lib_dir)
        if name == 'librnnoise.so' or name.startswith('librnnoise.so.')
    )
rnnoise_ok = bool(rnnoise.is_available())
if rnnoise_files:
    if not rnnoise_ok:
        raise SystemExit('运行时自检失败: 已打包 %s 但无法加载: %s'
                         % (', '.join(rnnoise_files),
                            rnnoise.load_error() or '未知错误'))
    for name in rnnoise_files:
        try:
            ctypes.CDLL(os.path.join(lib_dir, name))
        except OSError as exc:
            raise SystemExit('运行时自检失败: 无法加载打包的 %s: %s'
                             % (name, exc))
    print('自检: %s 已打包并可加载' % ', '.join(rnnoise_files))
elif rnnoise_ok:
    print('自检: 未打包 librnnoise（当前宿主提供）')
else:
    print('自检: 未打包 librnnoise，当前宿主也不可用: '
          + (rnnoise.load_error() or '未知错误'))
PY_SELFCHECK
); then
    die "AppDir 运行时自检失败（见上方错误）。请确认构建机已安装 GTK4/libadwaita/PyGObject/numpy/scipy，且这些 Python 包来自 Python $PY_VER 的 site-packages，然后重试。"
fi
info "AppDir 运行时自检通过"

# ---------------------------------------------------------------------------
# Audio tool wrapper / ldd and AppRun CLI self-checks
# ---------------------------------------------------------------------------
check_ldd_resolves() {
    local label="$1" file="$2" out
    if ! out="$(LD_LIBRARY_PATH="$APP_DIR/usr/lib" ldd "$file" 2>&1)"; then
        printf '%s\n' "$out" >&2
        die "运行时自检失败: ldd 无法检查 $label ($file)"
    fi
    if grep -q 'not found' <<< "$out"; then
        printf '%s\n' "$out" >&2
        die "运行时自检失败: $label 存在未解析的动态库依赖"
    fi
}
check_ldd_resolves "python$PY_VER" "$APP_DIR/usr/bin/python$PY_VER"
for tool in "${AUDIO_TOOLS_PACKAGED[@]}"; do
    check_ldd_resolves "音频工具 $tool" "$AUDIO_TOOLS_EXEC_DIR/$tool"
done

for tool in pw-dump pw-cli; do
    wrapper="$APP_DIR/usr/bin/$tool"
    [ -x "$wrapper" ] || continue
    if ! tool_out="$(env -i PATH=/usr/bin:/bin "$wrapper" --version 2>&1)"; then
        printf '%s\n' "$tool_out" >&2
        die "运行时自检失败: 清空宿主环境后打包的 $tool --version 执行失败"
    fi
    [ -n "$tool_out" ] || die "运行时自检失败: 打包的 $tool --version 无输出"
done
info "PipeWire 客户端包装器版本自检通过（pw-dump / pw-cli）"

VERSION_OUT="$("$APP_DIR/AppRun" --version)" || die "AppRun --version 执行失败"
if [ "$VERSION_OUT" != "DualSense Linux $BUILD_VERSION" ]; then
    die "AppRun --version 输出不匹配: 期望 'DualSense Linux $BUILD_VERSION'，实际 '$VERSION_OUT'"
fi
info "AppRun --version 自检通过: $VERSION_OUT"

if [ -f "$APP_DATA_ROOT/ds5/envcheck.py" ]; then
    info "执行 AppRun --check 自检..."
    set +e
    CHECK_OUT="$("$APP_DIR/AppRun" --check 2>&1)"
    CHECK_RC=$?
    set -e
    if grep -q 'Traceback (most recent call last)' <<< "$CHECK_OUT"; then
        printf '%s\n' "$CHECK_OUT" >&2
        die "AppRun --check 执行失败（Python 运行错误，见上）"
    fi
    if [ "$CHECK_RC" -ne 0 ]; then
        warn "AppRun --check 已可执行，但返回非零退出码 $CHECK_RC（可能表示当前构建环境缺少运行条件，而非打包缺陷）:"
        printf '%s\n' "$CHECK_OUT" | sed 's/^/  /' >&2
    else
        info "AppRun --check 自检通过"
    fi
else
    info "未找到 ds5/envcheck.py，跳过 AppRun --check 自检（模块尚未提供）。"
fi

# ---------------------------------------------------------------------------
# glibc symbol-version baseline check
# ---------------------------------------------------------------------------
version_is_greater() {
    local a="$1" b="$2"
    local IFS='.'
    local -a av bv
    read -r -a av <<< "$a"
    read -r -a bv <<< "$b"
    local i n="${#av[@]}" m="${#bv[@]}" x y
    [ "$n" -ge "$m" ] || n="$m"
    for ((i = 0; i < n; i++)); do
        x="${av[i]:-0}"
        y="${bv[i]:-0}"
        [[ "$x" =~ ^[0-9]+$ ]] || x=0
        [[ "$y" =~ ^[0-9]+$ ]] || y=0
        if ((10#$x > 10#$y)); then
            return 0
        fi
        if ((10#$x < 10#$y)); then
            return 1
        fi
    done
    return 1
}

GLIBC_SCAN_TMP=""
cleanup_glibc_tmp() {
    if [ -n "$GLIBC_SCAN_TMP" ]; then
        rm -f -- "$GLIBC_SCAN_TMP" 2>/dev/null || true
    fi
}
trap cleanup_glibc_tmp EXIT

scan_glibc_max_version() {
    local dir="$1" tmp="$2" f
    while IFS= read -r -d '' f; do
        readelf --version-info -- "$f" 2>/dev/null \
            | grep -oE 'GLIBC_[0-9]+(\.[0-9]+)+' \
            | sed 's/^GLIBC_//' >> "$tmp" || true
    done < <(find "$dir" -type f \
        \( -name '*.so' -o -name '*.so.*' \
           -o -path "$dir/usr/bin/*" \
           -o -path "$dir/usr/libexec/*" \) -print0 2>/dev/null)
    if [ -s "$tmp" ]; then
        sort -Vu "$tmp" | tail -n 1
    fi
}

if ! command -v readelf >/dev/null 2>&1; then
    if [ "$ENFORCE_BASELINE" -eq 1 ]; then
        die "未找到 readelf，无法执行 glibc 符号版本基线检查（--release / DS5_ENFORCE_BASELINE=1）。请手动安装 binutils 后重试: Arch: sudo pacman -S binutils; Debian/Ubuntu: sudo apt install binutils; Fedora: sudo dnf install binutils"
    else
        warn "未找到 readelf（binutils），跳过 glibc 符号版本基线检查；发布构建请手动安装 binutils 并设置 DS5_ENFORCE_BASELINE=1。"
    fi
else
    GLIBC_SCAN_TMP="$(mktemp "${TMPDIR:-/tmp}/dualsense-glibc.XXXXXX")"
    GLIBC_MAX="$(scan_glibc_max_version "$APP_DIR" "$GLIBC_SCAN_TMP" || true)"
    rm -f -- "$GLIBC_SCAN_TMP" 2>/dev/null || true
    GLIBC_SCAN_TMP=""
    if [ -z "$GLIBC_MAX" ]; then
        warn "未在 AppDir 的 ELF 中检测到 GLIBC 符号版本，无法确认 glibc 基线。"
        if [ "$ENFORCE_BASELINE" -eq 1 ]; then
            die "发布模式无法确认 glibc 基线（readelf 未输出 GLIBC 版本）；请检查 binutils/readelf 安装。"
        fi
    elif version_is_greater "$GLIBC_MAX" "$BASELINE_GLIBC"; then
        if [ "$ENFORCE_BASELINE" -eq 1 ]; then
            die "glibc 基线检查失败: 打包的 ELF 需要 GLIBC_${GLIBC_MAX}，高于 Ubuntu 22.04 基线 GLIBC_${BASELINE_GLIBC}。请在 Ubuntu 22.04（glibc 2.35）环境/容器内构建。"
        else
            warn "glibc 基线检查: 检测到 GLIBC_${GLIBC_MAX}，高于 Ubuntu 22.04 基线 GLIBC_${BASELINE_GLIBC}；此本地构建产物可能无法在 Ubuntu 22.04 上运行。发布构建请设置 DS5_ENFORCE_BASELINE=1 或使用 tools/build_release.sh 在 22.04 环境中构建。"
        fi
    else
        info "glibc 基线检查通过: 最高 GLIBC_${GLIBC_MAX}（基线 GLIBC_${BASELINE_GLIBC}）"
    fi
fi

if [ "$ENFORCE_BASELINE" -eq 1 ] && [ "$PY_VER" != "3.10" ]; then
    if [ "$ALLOW_NON_BASELINE_PYTHON" -eq 1 ]; then
        warn "发布模式基线覆盖: 当前打包 Python ${PY_VER}，Ubuntu 22.04 基线为 Python 3.10（已设置 DS5_ALLOW_NON_BASELINE_PYTHON=1）。"
    else
        die "Python 基线检查失败: 发布模式要求打包 Python 3.10（Ubuntu 22.04 基线），当前为 Python ${PY_VER}。请使用 /usr/bin/python3（3.10）构建；如确需使用其他版本，请显式设置 DS5_ALLOW_NON_BASELINE_PYTHON=1 覆盖。"
    fi
fi

info "AppDir 已生成: $APP_DIR"
info "AppDir 大小: $(du -sh -- "$APP_DIR" | awk '{print $1}')"
if [ "$USE_APPIMAGETOOL" -eq 0 ]; then
    info "已跳过 AppImage 打包（--appdir-only）。可直接运行: $APP_DIR/AppRun"
    exit 0
fi

mkdir -p -- "$(dirname -- "$OUTPUT")"
rm -f -- "$OUTPUT"
info "使用 appimagetool 生成 AppImage: $OUTPUT"
APPIMAGETOOL_EXTRA_ARGS=()
if [ -n "$APPIMAGE_RUNTIME_FILE" ]; then
    info "使用指定 AppImage runtime: $APPIMAGE_RUNTIME_FILE"
    APPIMAGETOOL_EXTRA_ARGS+=(--runtime-file "$APPIMAGE_RUNTIME_FILE")
fi
if ! ARCH="$APP_ARCH" "$APPIMAGETOOL_CMD" "${APPIMAGETOOL_EXTRA_ARGS[@]}" "$APP_DIR" "$OUTPUT"; then
    die "appimagetool 运行失败；请检查 appimagetool 安装与 FUSE/runtime 配置后重试（本脚本不会自动下载任何内容）。"
fi
[ -s "$OUTPUT" ] || die "appimagetool 未生成有效输出文件: $OUTPUT"
info "AppImage 已生成: $OUTPUT"
info "AppImage 大小: $(du -h -- "$OUTPUT" | awk '{print $1}')"
