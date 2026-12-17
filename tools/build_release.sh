#!/usr/bin/env bash
# One-shot release build for DualSense Linux on the Ubuntu 22.04 baseline
# (glibc 2.35, Python 3.10).  Forces the glibc baseline check, builds the
# self-contained AppImage and tar.gz (or only AppDir + tar.gz with
# --appdir-only), verifies artifacts and writes build/SHA256SUMS.
#
# This script never pulls containers or installs packages.  Prepare the
# Ubuntu 22.04 build environment first; missing dependencies are reported by
# tools/build_appimage.sh with manual install hints.
set -euo pipefail
umask 022

SCRIPT_DIR="$(cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd -P)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd -P)"
BUILD_DIR="$REPO_ROOT/build"
APP_DIR="$BUILD_DIR/AppDir"
VERSION_FILE="$REPO_ROOT/VERSION"

die() { printf '错误: %s\n' "$*" >&2; exit 1; }
warn() { printf '警告: %s\n' "$*" >&2; }
info() { printf '%s\n' "$*"; }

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

usage() {
    cat <<'EOF'
用法: tools/build_release.sh [--tag <tag>] [--allow-untagged] [--appdir-only]

在 Ubuntu 22.04 基线环境（glibc 2.35，Python 3.10）中一键构建发布产物:
  build/DualSense-Linux-<version>-<arch>.AppImage
  build/DualSense-Linux-<version>-<arch>.tar.gz
  build/SHA256SUMS
并强制启用 glibc 基线检查（DS5_ENFORCE_BASELINE=1）。

选项:
  --tag <tag>        严格校验给定 git tag 与 VERSION 一致（去掉 refs/tags/ 与
                     前缀 v 后比较；CI 可传 --tag "$GITHUB_REF_NAME"）
  --allow-untagged   当前提交没有精确 git tag 时不发出警告并继续构建
  --appdir-only      只构建 AppDir 与 tar.gz（不调用 appimagetool，不需要
                     mksquashfs；SHA256SUMS 仅列出现有产物）
  -h, --help         显示本帮助

环境变量:
  VERSION            覆盖仓库 VERSION 文件中的版本号（需为非空安全字符）
  PYTHON             传给构建脚本的 Python 解释器
  APPIMAGETOOL       传给 tools/build_appimage.sh 的 appimagetool 路径/命令
  APPIMAGE_RUNTIME   可选的固定 AppImage runtime 文件路径（传给 appimagetool --runtime-file）

注意: 本脚本不会自动下载或安装依赖，也不会自动调用 docker/podman；请先在
Ubuntu 22.04 容器/虚拟机中准备好构建依赖，缺少依赖时由构建脚本打印提示并失败。
EOF
}

TAG=""
TAG_SET=0
ALLOW_UNTAGGED=0
APPDIR_ONLY=0
while [ "$#" -gt 0 ]; do
    case "$1" in
        --tag)
            [ "$#" -ge 2 ] || { printf '错误: --tag 需要参数\n' >&2; usage >&2; exit 2; }
            TAG="$2"
            TAG_SET=1
            shift 2
            ;;
        --tag=*)
            TAG="${1#--tag=}"
            TAG_SET=1
            shift
            ;;
        --allow-untagged)
            ALLOW_UNTAGGED=1
            shift
            ;;
        --appdir-only)
            APPDIR_ONLY=1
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
            die "不接受位置参数: $1"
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

validate_tag() {
    local raw="$1" normalized
    case "$raw" in
        refs/tags/*) normalized="${raw#refs/tags/}" ;;
        *) normalized="$raw" ;;
    esac
    case "$normalized" in
        v*) normalized="${normalized#v}" ;;
    esac
    [ -n "$normalized" ] || die "git tag 为空，无法校验版本"
    if [ "$normalized" != "$BUILD_VERSION" ]; then
        die "git tag '$raw' 与 VERSION '$BUILD_VERSION' 不一致（期望 v$BUILD_VERSION 或 $BUILD_VERSION）"
    fi
    info "tag 校验通过: $raw -> $BUILD_VERSION"
}

if [ "$TAG_SET" -eq 1 ]; then
    validate_tag "$TAG"
else
    DETECTED_TAG=""
    if command -v git >/dev/null 2>&1 \
        && git -C "$REPO_ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        DETECTED_TAG="$(git -C "$REPO_ROOT" describe --tags --exact-match 2>/dev/null || true)"
    fi
    if [ -n "$DETECTED_TAG" ]; then
        validate_tag "$DETECTED_TAG"
    elif [ "$ALLOW_UNTAGGED" -eq 1 ]; then
        info "未检测到当前提交的精确 git tag；已指定 --allow-untagged，按 VERSION=$BUILD_VERSION 继续。"
    else
        warn "未检测到当前提交的精确 git tag（期望 v$BUILD_VERSION）；继续构建。CI/发布时请传 --tag \"\$GITHUB_REF_NAME\" 严格校验，或加 --allow-untagged 静默。"
    fi
fi

[ -f "$SCRIPT_DIR/build_appimage.sh" ] || die "缺少构建脚本: $SCRIPT_DIR/build_appimage.sh"
[ -f "$SCRIPT_DIR/build_tarball.sh" ] || die "缺少构建脚本: $SCRIPT_DIR/build_tarball.sh"

ARTIFACT_BASE="DualSense-Linux-${BUILD_VERSION}-${APP_ARCH}"
APPIMAGE_PATH="$BUILD_DIR/${ARTIFACT_BASE}.AppImage"
TARBALL_PATH="$BUILD_DIR/${ARTIFACT_BASE}.tar.gz"
SUMS_PATH="$BUILD_DIR/SHA256SUMS"

export VERSION="$BUILD_VERSION"
export DS5_ENFORCE_BASELINE=1
info "发布版本: $BUILD_VERSION"
info "目标架构: $APP_ARCH"
info "已启用 DS5_ENFORCE_BASELINE=1（强制 glibc 2.35 基线检查）"

mkdir -p -- "$BUILD_DIR"
rm -f -- "$APPIMAGE_PATH" "$SUMS_PATH"

if [ "$APPDIR_ONLY" -eq 1 ]; then
    info "步骤 1/2: 构建并验证 AppDir（tools/build_appimage.sh --appdir-only --release）..."
    bash "$SCRIPT_DIR/build_appimage.sh" --appdir-only --release
else
    info "步骤 1/2: 构建 AppDir 并生成 AppImage（tools/build_appimage.sh --release）..."
    bash "$SCRIPT_DIR/build_appimage.sh" --release "$APPIMAGE_PATH"
fi

info "步骤 2/2: 打包 tar.gz（tools/build_tarball.sh --skip-build）..."
bash "$SCRIPT_DIR/build_tarball.sh" --skip-build

if [ "$APPDIR_ONLY" -eq 0 ]; then
    [ -f "$APPIMAGE_PATH" ] || die "未生成预期的 AppImage: $APPIMAGE_PATH"
    [ -s "$APPIMAGE_PATH" ] || die "AppImage 为空: $APPIMAGE_PATH"
fi
[ -f "$TARBALL_PATH" ] || die "未生成预期的 tar.gz: $TARBALL_PATH"
[ -s "$TARBALL_PATH" ] || die "tar.gz 为空: $TARBALL_PATH"

command -v sha256sum >/dev/null 2>&1 || die "未找到 sha256sum（coreutils）。请手动安装后重试: Arch: sudo pacman -S coreutils; Debian/Ubuntu: sudo apt install coreutils; Fedora: sudo dnf install coreutils"

SUMS_TMP=""
cleanup_sums_tmp() {
    if [ -n "$SUMS_TMP" ]; then
        rm -f -- "$SUMS_TMP" 2>/dev/null || true
    fi
}
trap cleanup_sums_tmp EXIT

SUMS_TMP="$(mktemp "$BUILD_DIR/.SHA256SUMS.XXXXXX")"
: > "$SUMS_TMP"
if [ "$APPDIR_ONLY" -eq 0 ]; then
    (cd "$BUILD_DIR" && sha256sum -- "$(basename -- "$APPIMAGE_PATH")") >> "$SUMS_TMP"
fi
(cd "$BUILD_DIR" && sha256sum -- "$(basename -- "$TARBALL_PATH")") >> "$SUMS_TMP"
chmod 644 -- "$SUMS_TMP"
mv -f -- "$SUMS_TMP" "$SUMS_PATH"
SUMS_TMP=""
trap - EXIT

if [ "$APPDIR_ONLY" -eq 0 ]; then
    info "AppImage 已生成: $APPIMAGE_PATH"
    info "AppImage 大小: $(du -h -- "$APPIMAGE_PATH" | awk '{print $1}')"
else
    info "已跳过 AppImage 生成（--appdir-only）。"
fi
info "tar.gz 已生成: $TARBALL_PATH"
info "tar.gz 大小: $(du -h -- "$TARBALL_PATH" | awk '{print $1}')"
info "校验文件已生成: $SUMS_PATH"
info "校验命令: (cd build && sha256sum -c SHA256SUMS)"
