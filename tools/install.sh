#!/bin/sh
# DS5Hub Linux tar.gz installer.
#
# Usage: ./install.sh [--no-root | --setup-root | --uninstall] [--help]
# This script lives at the root of the extracted tar.gz next to AppRun and usr/.
set -eu
umask 022
LC_ALL=C
export LC_ALL
SAFE_PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
PATH=$SAFE_PATH
export PATH

usage() {
    cat <<'EOF'
用法: ./install.sh [选项]

把 DS5Hub Linux 安装到当前用户，并尝试执行 root 级系统初始化
（加载内核模块、安装 udev 规则与 vhci-hcd 权限配置）。

选项:
  (无选项)        安装到当前用户，然后尝试执行 root 级初始化
  --no-root       安装/卸载时跳过 root 级初始化
  --setup-root    只执行 root 级初始化
  --uninstall     卸载用户级安装，并尝试移除 root 级系统配置
  -h, --help      显示本帮助

环境变量:
  XDG_DATA_HOME   用户数据目录（默认: $HOME/.local/share）

安装位置:
  应用目录: ${XDG_DATA_HOME:-$HOME/.local/share}/ds5hub-linux/app
  启动器:   $HOME/.local/bin/ds5hub-linux
  桌面文件: ${XDG_DATA_HOME:-$HOME/.local/share}/applications/dev.hpsy.DS5Hub.desktop
  图标:     ${XDG_DATA_HOME:-$HOME/.local/share}/icons/hicolor/
EOF
}

die() {
    printf '错误: %s\n' "$*" >&2
    exit 1
}

warn() {
    printf '警告: %s\n' "$*" >&2
}

info() {
    printf '%s\n' "$*"
}

# Escape a value for use inside double quotes in POSIX sh.
dquote_escape() {
    printf '%s' "$1" | sed 's/[\\"$`]/\\&/g'
}

# Escape a value for a quoted Exec= argument in a Desktop Entry file.
# First apply the Exec quoting layer (backslash, quote, backtick, dollar and
# percent field codes), then the desktop-entry string-escaping layer which
# doubles every backslash.  This matches ds5.appimage.desktop_exec_quote().
desktop_escape() {
    printf '%s' "$1" | sed \
        -e 's/\\/\\\\/g' \
        -e 's/"/\\"/g' \
        -e 's/`/\\`/g' \
        -e 's/\$/\\$/g' \
        -e 's/%/%%/g' \
        -e 's/\\/\\\\/g'
}

# ---------------------------------------------------------------------------
# Locate this script and parse options
# ---------------------------------------------------------------------------
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" 2>/dev/null && pwd -P)" || {
    printf '错误: 无法确定脚本所在目录\n' >&2
    exit 1
}
cd -- "$SCRIPT_DIR" || exit 1

ACTION=install
DO_ROOT=1
while [ "$#" -gt 0 ]; do
    case "$1" in
        --no-root)
            DO_ROOT=0
            shift
            ;;
        --setup-root)
            if [ "$ACTION" != install ] && [ "$ACTION" != setup-root ]; then
                printf '错误: --setup-root 不能与 --uninstall 同时使用\n' >&2
                exit 2
            fi
            ACTION=setup-root
            shift
            ;;
        --uninstall)
            if [ "$ACTION" != install ] && [ "$ACTION" != uninstall ]; then
                printf '错误: --uninstall 不能与 --setup-root 同时使用\n' >&2
                exit 2
            fi
            ACTION=uninstall
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        --)
            shift
            if [ "$#" -gt 0 ]; then
                printf '错误: 不接受位置参数: %s\n' "$1" >&2
                usage >&2
                exit 2
            fi
            ;;
        -*)
            printf '错误: 未知选项: %s\n' "$1" >&2
            usage >&2
            exit 2
            ;;
        *)
            printf '错误: 不接受位置参数: %s\n' "$1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

if [ "$ACTION" = setup-root ] && [ "$DO_ROOT" -eq 0 ]; then
    printf '错误: --setup-root 不能与 --no-root 同时使用\n' >&2
    exit 2
fi

# The user-level install must not run as root; root setup is requested on
# demand via sudo/pkexec.  Explicit --setup-root is allowed as root.
if [ "$(id -u)" -eq 0 ] && [ "$ACTION" != setup-root ]; then
    printf '错误: 请以普通桌面用户运行 install.sh（root 初始化会自行请求 sudo/pkexec）\n' >&2
    exit 1
fi

if [ -z "${HOME:-}" ]; then
    die "HOME 未设置，无法确定安装位置"
fi

_NL='
'
_CR="$(printf '\r')"

# Require clean absolute paths before using them in deletes/writes.
validate_user_path() {
    case "$1" in
        /*) ;;
        *) return 1 ;;
    esac
    case "$1" in
        *"$_NL"*|*"$_CR"*) return 1 ;;
    esac
    if printf '%s' "$1" | LC_ALL=C grep -q '[[:cntrl:]]'; then
        return 1
    fi
    case "$1/" in
        */../*) return 1 ;;
    esac
    return 0
}
strip_trailing_slash() {
    p="$1"
    while [ "$p" != "/" ] && [ "${p%/}" != "$p" ]; do
        p="${p%/}"
    done
    printf '%s' "$p"
}
validate_user_path "$HOME" || die "HOME 必须是绝对路径且不含 .. 或控制字符"
HOME="$(strip_trailing_slash "$HOME")"
if [ -n "${XDG_DATA_HOME:-}" ]; then
    validate_user_path "$XDG_DATA_HOME" || \
        die "XDG_DATA_HOME 必须是绝对路径且不含 .. 或控制字符"
    XDG_DATA_HOME="$(strip_trailing_slash "$XDG_DATA_HOME")"
fi

DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
APP_DIR="$DATA_HOME/ds5hub-linux/app"
LAUNCHER="$HOME/.local/bin/ds5hub-linux"
APPLICATIONS_DIR="$DATA_HOME/applications"
DESKTOP_DEST="$APPLICATIONS_DIR/dev.hpsy.DS5Hub.desktop"
ICON_ROOT="$DATA_HOME/icons/hicolor"
INSTALL_SCRIPT_PATH="$SCRIPT_DIR/install.sh"
# Legacy dualsense-linux installation cleaned up during install/uninstall.
LEGACY_APP_ROOT="$DATA_HOME/dualsense-linux"
LEGACY_APP_DIR="$LEGACY_APP_ROOT/app"
LEGACY_LAUNCHER="$HOME/.local/bin/dualsense-linux"
LEGACY_DESKTOP_DEST="$APPLICATIONS_DIR/dev.hpsy.DualSense.desktop"

TMP_LAUNCHER=""
TMP_DESKTOP=""
PKG_VERSION=""
cleanup() {
    [ -z "${TMP_LAUNCHER:-}" ] || rm -f -- "$TMP_LAUNCHER" 2>/dev/null || true
    [ -z "${TMP_DESKTOP:-}" ] || rm -f -- "$TMP_DESKTOP" 2>/dev/null || true
}
trap cleanup 0

# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------
remove_user_icons() {
    if [ -d "$ICON_ROOT" ]; then
        find "$ICON_ROOT" -type f \
            \( -name 'dev.hpsy.DS5Hub.*' -o -name 'dev.hpsy.DualSense.*' \) \
            -exec rm -f -- {} + 2>/dev/null || true
    fi
}

remove_legacy_user_install() {
    rm -f -- "$LEGACY_LAUNCHER"
    rm -f -- "$LEGACY_DESKTOP_DEST"
    if [ -d "$LEGACY_APP_ROOT" ] && [ ! -L "$LEGACY_APP_ROOT" ] \
            && [ -d "$LEGACY_APP_DIR" ] && [ ! -L "$LEGACY_APP_DIR" ]; then
        rm -rf -- "$LEGACY_APP_DIR"
    fi
    if [ -d "$LEGACY_APP_ROOT" ] && [ ! -L "$LEGACY_APP_ROOT" ]; then
        rmdir -- "$LEGACY_APP_ROOT" 2>/dev/null || true
    fi
}

refresh_caches() {
    if command -v update-desktop-database >/dev/null 2>&1; then
        update-desktop-database "$APPLICATIONS_DIR" >/dev/null 2>&1 || true
    fi
    if command -v gtk-update-icon-cache >/dev/null 2>&1; then
        gtk-update-icon-cache -f -t "$ICON_ROOT" >/dev/null 2>&1 || true
    fi
}

normalize_arch() {
    case "$1" in
        x86_64|amd64) printf '%s' x86_64 ;;
        aarch64|arm64) printf '%s' aarch64 ;;
        *) printf '%s' "$1" ;;
    esac
}

check_package_arch() {
    build_info="$SCRIPT_DIR/usr/share/ds5hub-linux/build-info"
    [ -f "$build_info" ] || return 0
    [ -r "$build_info" ] || die "无法读取安装包信息: $build_info"

    pkg_arch=""
    pkg_version=""
    while IFS='=' read -r key value || [ -n "${key:-}" ]; do
        [ -n "${key:-}" ] || continue
        value="${value:-}"
        value="${value%"$_CR"}"
        case "$key" in
            ARCH) pkg_arch="$value" ;;
            VERSION) pkg_version="$value" ;;
        esac
    done < "$build_info"
    PKG_VERSION="$pkg_version"

    [ -n "$pkg_arch" ] || return 0

    host_raw="$(uname -m)"
    host_arch="$(normalize_arch "$host_raw")"
    case "$host_arch" in
        x86_64|aarch64) ;;
        *) die "无法识别当前系统架构: $host_raw（仅支持 x86_64 与 aarch64）" ;;
    esac
    pkg_arch_norm="$(normalize_arch "$pkg_arch")"
    if [ "$pkg_arch_norm" != "$host_arch" ]; then
        die "安装包架构 ($pkg_arch) 与当前系统架构 ($host_raw, 对应 $host_arch) 不匹配；请下载适配 $host_arch 的安装包（DS5Hub-Linux-<版本>-$host_arch.tar.gz）后重试"
    fi
    return 0
}

read_package_version() {
    v="${PKG_VERSION:-}"
    if [ -z "$v" ] && [ -f "$SCRIPT_DIR/usr/share/doc/ds5hub-linux/VERSION" ]; then
        IFS= read -r v < "$SCRIPT_DIR/usr/share/doc/ds5hub-linux/VERSION" || true
    fi
    if [ -z "$v" ] && [ -f "$SCRIPT_DIR/VERSION" ]; then
        IFS= read -r v < "$SCRIPT_DIR/VERSION" || true
    fi
    v="${v%"$_CR"}"
    printf '%s' "$v"
}

install_app_files() {
    if [ ! -f "$SCRIPT_DIR/AppRun" ]; then
        die "未找到 $SCRIPT_DIR/AppRun；请在解压后的 DS5Hub-Linux 发行目录中运行 install.sh"
    fi

    # Refuse to delete the directory this script runs from.
    case "$SCRIPT_DIR/" in
        "$APP_DIR"/*)
            die "请在解压后的发行包目录中运行 install.sh，而不是在已安装的 app 目录内运行"
            ;;
    esac

    info "安装应用文件到: $APP_DIR"
    rm -rf -- "$APP_DIR"
    mkdir -p -- "$APP_DIR"
    cp -a -- "$SCRIPT_DIR/." "$APP_DIR/"
    rm -f -- "$APP_DIR/install.sh"
    chmod 700 -- "$APP_DIR"

    if [ ! -e "$APP_DIR/AppRun" ]; then
        die "安装失败: $APP_DIR/AppRun 不存在"
    fi
}

install_launcher() {
    mkdir -p -- "$HOME/.local/bin"
    exec_path="$APP_DIR/AppRun"
    escaped_path="$(dquote_escape "$exec_path")"
    TMP_LAUNCHER="$(mktemp "$HOME/.local/bin/.ds5hub-linux.XXXXXX")"
    {
        printf '%s\n' '#!/bin/sh'
        printf 'exec "%s" "$@"\n' "$escaped_path"
    } > "$TMP_LAUNCHER"
    chmod 755 -- "$TMP_LAUNCHER"
    mv -f -- "$TMP_LAUNCHER" "$LAUNCHER"
    TMP_LAUNCHER=""
    info "已创建启动器: $LAUNCHER"
}

install_desktop_entry() {
    mkdir -p -- "$APPLICATIONS_DIR"

    template=""
    for candidate in \
        "$APP_DIR/usr/share/applications/dev.hpsy.DS5Hub.desktop" \
        "$APP_DIR/dev.hpsy.DS5Hub.desktop" \
        "$SCRIPT_DIR/usr/share/applications/dev.hpsy.DS5Hub.desktop" \
        "$SCRIPT_DIR/dev.hpsy.DS5Hub.desktop"
    do
        if [ -f "$candidate" ]; then
            template="$candidate"
            break
        fi
    done

    escaped_exec="$(desktop_escape "$LAUNCHER")"
    TMP_DESKTOP="$(mktemp "$APPLICATIONS_DIR/.dev.hpsy.DS5Hub.desktop.XXXXXX")"
    if [ -n "$template" ]; then
        DS5_DESKTOP_EXEC="$escaped_exec" awk '
            BEGIN { exec_line = "Exec=\"" ENVIRON["DS5_DESKTOP_EXEC"] "\"" }
            /^Exec[[:space:]]*=/ {
                if (!done) { print exec_line; done = 1 }
                next
            }
            { print }
            END { if (!done) print exec_line }
        ' "$template" > "$TMP_DESKTOP"
    else
        {
            printf '%s\n' '[Desktop Entry]'
            printf '%s\n' 'Type=Application'
            printf '%s\n' 'Name=DS5Hub Linux'
            printf '%s\n' 'GenericName=Controller Control Panel'
            printf '%s\n' 'Comment=DualSense controller control panel with audio, haptics and Bluetooth bridge'
            printf 'Exec="%s"\n' "$escaped_exec"
            printf '%s\n' 'Icon=dev.hpsy.DS5Hub'
            printf '%s\n' 'Terminal=false'
            printf '%s\n' 'Categories=Settings;HardwareSettings;'
            printf '%s\n' 'StartupNotify=true'
            printf '%s\n' 'StartupWMClass=dev.hpsy.DS5Hub'
        } > "$TMP_DESKTOP"
    fi
    chmod 644 -- "$TMP_DESKTOP"
    mv -f -- "$TMP_DESKTOP" "$DESKTOP_DEST"
    TMP_DESKTOP=""
    info "已安装桌面文件: $DESKTOP_DEST"
}

install_icons() {
    remove_user_icons
    icon_count=0

    if [ -d "$APP_DIR/usr/share/icons/hicolor" ]; then
        for size_dir in "$APP_DIR/usr/share/icons/hicolor"/*; do
            [ -d "$size_dir/apps" ] || continue
            size_name="${size_dir##*/}"
            for icon in "$size_dir/apps"/dev.hpsy.DS5Hub.*; do
                [ -f "$icon" ] || continue
                dest_dir="$ICON_ROOT/$size_name/apps"
                mkdir -p -- "$dest_dir"
                cp -p -- "$icon" "$dest_dir/"
                icon_count=$((icon_count + 1))
            done
        done
    fi

    if [ "$icon_count" -eq 0 ]; then
        fallback_icon=""
        if [ -f "$APP_DIR/dev.hpsy.DS5Hub.png" ]; then
            fallback_icon="$APP_DIR/dev.hpsy.DS5Hub.png"
        elif [ -e "$APP_DIR/.DirIcon" ]; then
            fallback_icon="$APP_DIR/.DirIcon"
        fi
        if [ -n "$fallback_icon" ]; then
            mkdir -p -- "$ICON_ROOT/256x256/apps"
            cp -p -- "$fallback_icon" "$ICON_ROOT/256x256/apps/dev.hpsy.DS5Hub.png"
            icon_count=1
        fi
    fi

    if [ "$icon_count" -gt 0 ]; then
        info "已安装 $icon_count 个图标到: $ICON_ROOT"
    else
        warn "未找到可安装的应用图标（dev.hpsy.DS5Hub.*）"
    fi
}

install_for_user() {
    install_app_files
    install_launcher
    install_desktop_entry
    install_icons
    remove_legacy_user_install
    refresh_caches

    installed_version="$(read_package_version)"
    if [ -n "$installed_version" ]; then
        info "用户级安装完成（版本 $installed_version）。"
    else
        info "用户级安装完成。"
    fi
    info "  应用目录: $APP_DIR"
    info "  启动器:   $LAUNCHER"
    info "  桌面文件: $DESKTOP_DEST"
}

# Execute the root helper script as root when possible.
# Returns 0 on success, 127 when neither sudo nor pkexec is available, or the
# helper's/front-end's exit status on failure.  Sets ROOT_PRIV_TOOL_MISSING=1
# for the 127 case.
ROOT_PRIV_TOOL_MISSING=0
invoke_root_sh() {
    ROOT_PRIV_TOOL_MISSING=0
    RV_SCRIPT="$1"
    shift

    case "$RV_SCRIPT" in
        /*) ;;
        *)
            printf '错误: root 初始化脚本路径必须是绝对路径: %s\n' "$RV_SCRIPT" >&2
            return 1
            ;;
    esac
    if [ -L "$RV_SCRIPT" ] || [ ! -f "$RV_SCRIPT" ]; then
        printf '错误: root 初始化脚本不是普通文件: %s\n' "$RV_SCRIPT" >&2
        return 1
    fi
    # Resolve symlinked parent directories (e.g. a symlinked HOME) before
    # validating the directory chain, while still rejecting a symlink script.
    RV_SCRIPT="$(readlink -f -- "$RV_SCRIPT")" || {
        printf '错误: 无法解析 root 初始化脚本路径: %s\n' "$RV_SCRIPT" >&2
        return 1
    }
    if [ ! -f "$RV_SCRIPT" ]; then
        printf '错误: root 初始化脚本不是普通文件: %s\n' "$RV_SCRIPT" >&2
        return 1
    fi
    RV_OWNER="$(stat -c %u -- "$RV_SCRIPT")" || {
        printf '错误: 无法读取 root 初始化脚本属性: %s\n' "$RV_SCRIPT" >&2
        return 1
    }
    RV_MODE="$(stat -c %a -- "$RV_SCRIPT")" || {
        printf '错误: 无法读取 root 初始化脚本权限: %s\n' "$RV_SCRIPT" >&2
        return 1
    }
    if [ $(( 0$RV_MODE & 022 )) -ne 0 ]; then
        printf '错误: root 初始化脚本不得为组/其他用户可写: %s\n' "$RV_SCRIPT" >&2
        return 1
    fi
    CUR_UID="$(id -u)"
    owner_ok=0
    if [ "$CUR_UID" -ne 0 ]; then
        if [ "$RV_OWNER" = "$CUR_UID" ] || [ "$RV_OWNER" = 0 ]; then
            owner_ok=1
        fi
    else
        [ "$RV_OWNER" = 0 ] && owner_ok=1
        for allowed in "${SUDO_UID:-}" "${PKEXEC_UID:-}"; do
            case "$allowed" in
                ''|*[!0-9]*) continue ;;
            esac
            [ "$RV_OWNER" = "$allowed" ] && owner_ok=1
        done
    fi
    if [ "$owner_ok" -ne 1 ]; then
        printf '错误: root 初始化脚本所有者不受信任: %s\n' "$RV_SCRIPT" >&2
        return 1
    fi
    # Reject non-sticky group/world-writable parent directories so another
    # local user cannot swap the script while we are reading it.
    RV_DIR="$(dirname -- "$RV_SCRIPT")"
    while :; do
        if [ -L "$RV_DIR" ] || [ ! -d "$RV_DIR" ]; then
            printf '错误: root 初始化脚本目录不受信任: %s\n' "$RV_DIR" >&2
            return 1
        fi
        if ! RV_BAD="$(find "$RV_DIR" -maxdepth 0 \
                \( -perm -002 -o -perm -020 \) ! -perm -1000 -print 2>/dev/null)"; then
            printf '错误: 无法校验 root 初始化脚本目录: %s\n' "$RV_DIR" >&2
            return 1
        fi
        if [ -n "$RV_BAD" ]; then
            printf '错误: root 初始化脚本所在目录不得为共享可写: %s\n' "$RV_DIR" >&2
            return 1
        fi
        [ "$RV_DIR" = "/" ] && break
        RV_DIR="$(dirname -- "$RV_DIR")"
    done

    # Snapshot the script in this (unprivileged) process and feed the
    # snapshot to root via a pipe; root never opens the user-writable path.
    RV_CONTENT="$(cat -- "$RV_SCRIPT")" || {
        printf '错误: 无法读取 root 初始化脚本: %s\n' "$RV_SCRIPT" >&2
        return 1
    }
    if [ -z "$RV_CONTENT" ]; then
        printf '错误: root 初始化脚本为空: %s\n' "$RV_SCRIPT" >&2
        return 1
    fi

    if [ "$CUR_UID" -eq 0 ]; then
        (
            umask 022
            # Keep identity variables supplied by a real sudo/pkexec caller,
            # but never trust DS5_USER and reject malformed numeric IDs.
            unset LD_LIBRARY_PATH LD_PRELOAD LD_AUDIT GCONV_PATH LOCPATH \
                  PYTHONHOME PYTHONPATH PYTHONSTARTUP \
                  DS5_USER BASH_ENV ENV SUDO_ASKPASS CDPATH 2>/dev/null || true
            case "${SUDO_UID:-}" in ''|*[!0-9]*) unset SUDO_UID ;; esac
            case "${SUDO_GID:-}" in ''|*[!0-9]*) unset SUDO_GID ;; esac
            case "${PKEXEC_UID:-}" in ''|*[!0-9]*) unset PKEXEC_UID ;; esac
            unset SHELLOPTS BASHOPTS 2>/dev/null || true
            PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
            export PATH
            printf '%s\n' "$RV_CONTENT" | env -u SHELLOPTS -u BASHOPTS \
                /bin/sh -s -- "$@"
        )
        return $?
    fi
    # Resolve privilege front-ends from the fixed SAFE_PATH, never from the
    # caller-controlled PATH, and validate each candidate after resolution
    # (readlink -f follows symlinks; the final resolved path must be an
    # absolute regular executable file, root-owned, not group/other writable).
    # Symlink candidates are allowed only when their target passes validation.
    PKEXEC_BIN=""
    SUDO_BIN=""
    priv_name=""
    priv_found=""
    priv_rest=""
    priv_dir=""
    priv_candidate=""
    priv_resolved=""
    priv_owner=""
    priv_mode=""
    for priv_name in pkexec sudo; do
        priv_found=""
        priv_rest="$SAFE_PATH:"
        while [ -n "$priv_rest" ]; do
            priv_dir="${priv_rest%%:*}"
            priv_rest="${priv_rest#*:}"
            [ -n "$priv_dir" ] || continue
            case "$priv_dir" in
                /*) ;;
                *) continue ;;
            esac
            priv_candidate="$priv_dir/$priv_name"
            if [ ! -e "$priv_candidate" ] && [ ! -L "$priv_candidate" ]; then
                continue
            fi
            priv_resolved="$(readlink -f -- "$priv_candidate" 2>/dev/null || true)"
            if [ -z "$priv_resolved" ] \
                    || [ "${priv_resolved#/}" = "$priv_resolved" ] \
                    || [ -L "$priv_resolved" ] \
                    || [ ! -f "$priv_resolved" ]; then
                printf '警告: 忽略不安全的提权工具（不是普通文件）: %s\n' \
                    "$priv_candidate" >&2
                continue
            fi
            priv_owner="$(stat -c %u -- "$priv_resolved" 2>/dev/null || true)"
            if [ "$priv_owner" != "0" ]; then
                printf '警告: 忽略不安全的提权工具（所有者不是 root）: %s\n' \
                    "$priv_candidate" >&2
                continue
            fi
            priv_mode="$(stat -c %a -- "$priv_resolved" 2>/dev/null || true)"
            case "$priv_mode" in
                ''|*[!0-7]*)
                    printf '警告: 无法校验提权工具权限: %s\n' \
                        "$priv_candidate" >&2
                    continue
                    ;;
            esac
            if [ $(( 0$priv_mode & 022 )) -ne 0 ]; then
                printf '警告: 忽略组/其他用户可写的提权工具: %s\n' \
                    "$priv_candidate" >&2
                continue
            fi
            if [ ! -x "$priv_resolved" ]; then
                printf '警告: 提权工具不可执行: %s\n' "$priv_candidate" >&2
                continue
            fi
            priv_found="$priv_resolved"
            break
        done
        if [ "$priv_name" = "pkexec" ]; then
            PKEXEC_BIN="$priv_found"
        else
            SUDO_BIN="$priv_found"
        fi
    done
    if [ -z "$PKEXEC_BIN" ] && [ -z "$SUDO_BIN" ]; then
        ROOT_PRIV_TOOL_MISSING=1
        return 127
    fi

    # pkexec is preferred (matching ds5.appimage), but if it fails (for
    # example exit 126/127 in SSH sessions without a polkit agent) fall back
    # to a validated sudo.  Identity/loader variables stay scrubbed for both.
    if [ -n "$PKEXEC_BIN" ]; then
        priv_rc=0
        (
            umask 022
            unset LD_LIBRARY_PATH LD_PRELOAD LD_AUDIT GCONV_PATH LOCPATH \
                  PYTHONHOME PYTHONPATH PYTHONSTARTUP \
                  SUDO_USER SUDO_UID SUDO_GID PKEXEC_UID DS5_USER \
                  BASH_ENV ENV SUDO_ASKPASS CDPATH 2>/dev/null || true
            unset SHELLOPTS BASHOPTS 2>/dev/null || true
            PATH=$SAFE_PATH
            export PATH
            printf '%s\n' "$RV_CONTENT" | env -u SHELLOPTS -u BASHOPTS \
                "$PKEXEC_BIN" /bin/sh -s -- "$@"
        ) || priv_rc=$?
        if [ "$priv_rc" -eq 0 ]; then
            return 0
        fi
        if [ -n "$SUDO_BIN" ]; then
            printf '提示: pkexec 执行失败（退出码 %s），回退使用 sudo。\n' \
                "$priv_rc" >&2
        fi
    fi
    if [ -n "$SUDO_BIN" ]; then
        priv_rc=0
        (
            umask 022
            unset LD_LIBRARY_PATH LD_PRELOAD LD_AUDIT GCONV_PATH LOCPATH \
                  PYTHONHOME PYTHONPATH PYTHONSTARTUP \
                  SUDO_USER SUDO_UID SUDO_GID PKEXEC_UID DS5_USER \
                  BASH_ENV ENV SUDO_ASKPASS CDPATH 2>/dev/null || true
            unset SHELLOPTS BASHOPTS 2>/dev/null || true
            PATH=$SAFE_PATH
            export PATH
            printf '%s\n' "$RV_CONTENT" | env -u SHELLOPTS -u BASHOPTS \
                "$SUDO_BIN" /bin/sh -s -- "$@"
        ) || priv_rc=$?
        return "$priv_rc"
    fi
    return "$priv_rc"
}

resolve_root_script() {
    ROOT_SCRIPT=""
    # Prefer the helper shipped with the distribution directory we are running
    # from so an upgrade never executes an older installed helper.
    if [ -f "$SCRIPT_DIR/usr/share/ds5hub-linux/tools/setup_root.sh" ]; then
        ROOT_SCRIPT="$SCRIPT_DIR/usr/share/ds5hub-linux/tools/setup_root.sh"
        return 0
    fi
    if [ -f "$APP_DIR/usr/share/ds5hub-linux/tools/setup_root.sh" ]; then
        ROOT_SCRIPT="$APP_DIR/usr/share/ds5hub-linux/tools/setup_root.sh"
        return 0
    fi
    return 1
}

current_root_script() {
    if [ -f "$SCRIPT_DIR/usr/share/ds5hub-linux/tools/setup_root.sh" ]; then
        printf '%s' "$SCRIPT_DIR/usr/share/ds5hub-linux/tools/setup_root.sh"
    elif [ -f "$APP_DIR/usr/share/ds5hub-linux/tools/setup_root.sh" ]; then
        printf '%s' "$APP_DIR/usr/share/ds5hub-linux/tools/setup_root.sh"
    fi
}

run_root_setup() {
    if ! resolve_root_script; then
        printf '错误: 未找到 root 初始化脚本 usr/share/ds5hub-linux/tools/setup_root.sh\n' >&2
        return 1
    fi
    root_script_esc="$(dquote_escape "$ROOT_SCRIPT")"

    info "执行 root 初始化（需要管理员权限）..."
    rc=0
    invoke_root_sh "$ROOT_SCRIPT" || rc=$?
    if [ "$rc" -eq 0 ]; then
        info "root 初始化完成。"
        return 0
    fi

    if [ "$ROOT_PRIV_TOOL_MISSING" -eq 1 ]; then
        printf '错误: 未找到 sudo 或 pkexec，无法执行 root 级初始化。\n' >&2
    else
        printf '错误: root 初始化失败（退出码 %s）。\n' "$rc" >&2
    fi
    printf '请重试: "%s" --setup-root\n' \
        "$(dquote_escape "$INSTALL_SCRIPT_PATH")" >&2
    return 1
}

uninstall_root_setup() {
    if [ "$DO_ROOT" -eq 0 ]; then
        info "已跳过 root 级卸载（--no-root）。"
        return 0
    fi
    if ! resolve_root_script; then
        warn "未找到 root 初始化脚本，无法自动移除 root 级系统配置"
        return 0
    fi
    uninstall_script="$ROOT_SCRIPT"
    # Keep a manual-command hint that survives removal of APP_DIR.
    manual_root_script="$(current_root_script)"
    [ -n "$manual_root_script" ] || manual_root_script="$uninstall_script"
    uninstall_script_esc="$(dquote_escape "$manual_root_script")"

    info "尝试移除 root 级系统配置（需要管理员权限）..."
    rc=0
    invoke_root_sh "$uninstall_script" --uninstall || rc=$?
    if [ "$rc" -eq 0 ]; then
        info "root 级系统配置已移除。"
        return 0
    fi

    if [ "$ROOT_PRIV_TOOL_MISSING" -eq 1 ]; then
        warn "未找到 sudo 或 pkexec，跳过 root 级卸载"
    else
        warn "root 级卸载失败（退出码 $rc），继续清理用户级文件"
    fi
    printf '如需稍后手动移除系统配置，可再次运行: "%s" --uninstall\n' \
        "$(dquote_escape "$INSTALL_SCRIPT_PATH")" >&2
    return 0
}

uninstall_for_user() {
    uninstall_root_setup

    info "移除用户级安装..."
    rm -rf -- "$APP_DIR"
    rmdir -- "$DATA_HOME/ds5hub-linux" 2>/dev/null || true
    rm -f -- "$LAUNCHER"
    rm -f -- "$DESKTOP_DEST"
    remove_legacy_user_install
    remove_user_icons
    refresh_caches

    info "卸载完成。"
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
case "$ACTION" in
    install)
        check_package_arch
        install_for_user
        if [ "$DO_ROOT" -eq 1 ]; then
            rc=0
            run_root_setup || rc=$?
            if [ "$rc" -ne 0 ]; then
                printf '应用文件已安装，但 root 初始化未完成；系统级设备权限可能尚不可用。\n' >&2
                inst_esc="$(dquote_escape "$INSTALL_SCRIPT_PATH")"
                printf '安装程序仍在发行目录时，可运行: "%s" --setup-root\n' "$inst_esc" >&2
                exit 1
            fi
        else
            info "已跳过 root 初始化（--no-root）。"
            manual_root_script="$(current_root_script)"
            printf '稍后可运行: "%s" --setup-root\n' \
                "$(dquote_escape "$INSTALL_SCRIPT_PATH")"
            if [ -n "$manual_root_script" ]; then
                root_script_esc="$(dquote_escape "$manual_root_script")"
                printf '或手动执行: sudo sh "%s"\n' "$root_script_esc"
            fi
        fi
        ;;
    setup-root)
        rc=0
        run_root_setup || rc=$?
        exit "$rc"
        ;;
    uninstall)
        uninstall_for_user
        ;;
    *)
        die "内部错误: 未知操作 $ACTION"
        ;;
esac
