#!/usr/bin/env bash
# Build a self-contained tar.gz release for DualSense Linux with install.sh at
# the archive root (no FUSE/AppImage runtime required).
#
# The archive layout matches build/AppDir plus tools/install.sh:
#   DualSense-Linux-<arch>/
#     AppRun
#     install.sh
#     usr/...
#     dev.hpsy.DualSense.desktop
#     .DirIcon
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd -P)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd -P)"
BUILD_DIR="$REPO_ROOT/build"
APP_DIR="$BUILD_DIR/AppDir"

die() { printf '错误: %s\n' "$*" >&2; exit 1; }
info() { printf '%s\n' "$*"; }

usage() {
    cat <<'EOF'
用法: tools/build_tarball.sh [--skip-build] [--appdir-only]

构建不依赖 FUSE 的 tar.gz 发行包:
  build/DualSense-Linux-<arch>.tar.gz
（解压后目录内包含 AppRun、install.sh 与 usr/，运行 ./install.sh 安装。）

选项:
  --skip-build    跳过调用 tools/build_appimage.sh --appdir-only，
                  直接使用已存在的 build/AppDir
  --appdir-only   兼容选项（无操作）；AppDir 默认即以 --appdir-only 方式构建
  -h, --help      显示本帮助

环境变量:
  SKIP_BUILD=1    等价于 --skip-build（CONTROL=skip/skip-build 亦可）
  PYTHON          传递给 tools/build_appimage.sh 的 Python 解释器
EOF
}

SKIP_BUILD="${SKIP_BUILD:-0}"
case "$SKIP_BUILD" in
    1|true|TRUE|yes|YES) SKIP_BUILD=1 ;;
    *) SKIP_BUILD=0 ;;
esac
case "${CONTROL:-}" in
    skip|skip-build|SKIP|SKIP_BUILD) SKIP_BUILD=1 ;;
esac

while [ "$#" -gt 0 ]; do
    case "$1" in
        --skip-build)
            SKIP_BUILD=1
            shift
            ;;
        --appdir-only)
            # Accepted for compatibility: build/AppDir is always built via
            # tools/build_appimage.sh --appdir-only.
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        --)
            shift
            if [ "$#" -gt 0 ]; then
                die "不接受位置参数: $1"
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

RAW_ARCH="$(uname -m)"
case "$RAW_ARCH" in
    x86_64) APP_ARCH="x86_64" ;;
    aarch64|arm64) APP_ARCH="aarch64" ;;
    *) die "不支持的构建架构: $RAW_ARCH（仅支持 x86_64 与 aarch64）" ;;
esac

INSTALL_SCRIPT="$SCRIPT_DIR/install.sh"
[ -f "$INSTALL_SCRIPT" ] || die "缺少 install 脚本: $INSTALL_SCRIPT"

if [ "$SKIP_BUILD" -eq 1 ]; then
    info "跳过构建 AppDir（--skip-build），使用现有 build/AppDir"
else
    [ -f "$REPO_ROOT/tools/build_appimage.sh" ] || die "缺少构建脚本: $REPO_ROOT/tools/build_appimage.sh"
    info "构建并验证 AppDir（tools/build_appimage.sh --appdir-only）..."
    bash "$REPO_ROOT/tools/build_appimage.sh" --appdir-only
fi

if [ ! -d "$APP_DIR" ] || [ ! -f "$APP_DIR/AppRun" ]; then
    die "未找到有效的 build/AppDir（缺少 build/AppDir/AppRun）；请先运行 tools/build_appimage.sh --appdir-only"
fi

STAGING_NAME="DualSense-Linux-${APP_ARCH}"
STAGING_DIR="$BUILD_DIR/$STAGING_NAME"
TARBALL="$BUILD_DIR/$STAGING_NAME.tar.gz"
TMP_TARBALL=""

cleanup_tmp() {
    if [ -n "$TMP_TARBALL" ]; then
        rm -f -- "$TMP_TARBALL"
    fi
}
trap cleanup_tmp EXIT

info "准备暂存目录: $STAGING_DIR"
rm -rf -- "$STAGING_DIR"
mkdir -p -- "$STAGING_DIR"
cp -a -- "$APP_DIR/." "$STAGING_DIR/"
cp -a -- "$INSTALL_SCRIPT" "$STAGING_DIR/install.sh"
chmod 755 -- "$STAGING_DIR/install.sh"

[ -f "$STAGING_DIR/AppRun" ] || die "暂存目录缺少 AppRun"
[ -x "$STAGING_DIR/AppRun" ] || chmod 755 -- "$STAGING_DIR/AppRun"

mkdir -p -- "$BUILD_DIR"
info "生成 tar.gz: $TARBALL"
TMP_TARBALL="$(mktemp "$BUILD_DIR/.${STAGING_NAME}.tar.gz.XXXXXX")"
tar -C "$BUILD_DIR" -czf "$TMP_TARBALL" "$STAGING_NAME"
chmod 644 -- "$TMP_TARBALL"
mv -f -- "$TMP_TARBALL" "$TARBALL"
TMP_TARBALL=""
trap - EXIT

info "tar.gz 已生成: $TARBALL"
info "tar.gz 大小: $(du -h -- "$TARBALL" | awk '{print $1}')"
info "安装示例: tar -xzf $(basename -- "$TARBALL") && cd $STAGING_NAME && ./install.sh"
