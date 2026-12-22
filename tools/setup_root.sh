#!/bin/sh
# Root setup for DS5Hub Linux:
#  * load vhci-hcd + hid-playstation (and persist via modules-load.d)
#  * give the desktop user access to DualSense / DualSense Edge hidraw and
#    evdev nodes (VID 054c, PIDs 0ce6 / 0df2) via udev uaccess ACLs
#  * give the desktop user ownership of the vhci-hcd attach/detach sysfs
#    attributes (kept across reboots / module reloads by a udev rule and a
#    systemd oneshot service)
#  * install a strict root-only helper + sudoers rule for switching the
#    physical Bluetooth DualSense between hid-generic and playstation; global
#    HID driver attributes stay root-only
#
# Usage: sudo tools/setup_root.sh [--uninstall]
# The desktop user is taken from $SUDO_USER / $PKEXEC_UID / $SUDO_UID / $DS5_USER.
set -e
umask 022
LC_ALL=C
export LC_ALL
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH

MODULES_CONF=/etc/modules-load.d/ds5hub-linux.conf
UDEV_RULE=/etc/udev/rules.d/60-ds5hub-linux-perms.rules
PERMS_SCRIPT=/usr/local/libexec/ds5hub-linux-perms.sh
HID_DRIVER_HELPER=/usr/local/libexec/ds5hub-linux-hid-driver
SUDOERS_FILE=/etc/sudoers.d/ds5hub-linux-hid-driver
SERVICE=/etc/systemd/system/ds5hub-linux-perms.service
STATE_DIR=/var/lib/ds5hub-linux
STATE_FILE=/var/lib/ds5hub-linux/permissions-state
PERMISSIONS_STATE_VERSION=1
# Paths installed by releases before the ds5hub-linux rename; cleaned up on
# both install (upgrade) and uninstall so only one set of rules remains.
LEGACY_MODULES_CONF=/etc/modules-load.d/dualsense-linux.conf
LEGACY_UDEV_RULE=/etc/udev/rules.d/60-dualsense-linux-perms.rules
LEGACY_PERMS_SCRIPT=/usr/local/libexec/dualsense-linux-perms.sh
LEGACY_HID_DRIVER_HELPER=/usr/local/libexec/dualsense-linux-hid-driver
LEGACY_SUDOERS_FILE=/etc/sudoers.d/dualsense-linux-hid-driver
LEGACY_SERVICE=/etc/systemd/system/dualsense-linux-perms.service
LEGACY_SERVICE_WANTS=/etc/systemd/system/multi-user.target.wants/dualsense-linux-perms.service
LEGACY_STATE_DIR=/var/lib/dualsense-linux
LEGACY_STATE_FILE=/var/lib/dualsense-linux/permissions-state

if [ "$(id -u)" -ne 0 ]; then
    echo "setup_root.sh: must be run as root (e.g. sudo $0)" >&2
    exit 1
fi

run_udevadm() {
    if command -v udevadm >/dev/null 2>&1; then
        "$@" 2>/dev/null || true
    fi
}

restore_legacy_hid_perms() {
    # Global HID driver attributes and the hid module parameter affect every
    # HID device; keep them root-only. Older installs made some user-writable.
    for f in /sys/bus/hid/drivers/playstation/unbind \
             /sys/bus/hid/drivers/playstation/bind \
             /sys/bus/hid/drivers/hid-generic/unbind \
             /sys/bus/hid/drivers/hid-generic/bind; do
        [ -e "$f" ] || continue
        chown root:root "$f" 2>/dev/null || true
        chmod 200 "$f" 2>/dev/null || true
    done
    f=/sys/module/hid/parameters/ignore_special_drivers
    if [ -e "$f" ]; then
        chown root:root "$f" 2>/dev/null || true
        chmod 600 "$f" 2>/dev/null || true
    fi
}

remove_legacy_setup() {
    if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
        systemctl disable --now dualsense-linux-perms.service >/dev/null 2>&1 || true
    fi
    rm -f "$LEGACY_SERVICE" "$LEGACY_SERVICE_WANTS" "$LEGACY_UDEV_RULE" \
        "$LEGACY_PERMS_SCRIPT" "$LEGACY_HID_DRIVER_HELPER" \
        "$LEGACY_SUDOERS_FILE" "$LEGACY_MODULES_CONF" "$LEGACY_STATE_FILE"
    rmdir "$LEGACY_STATE_DIR" 2>/dev/null || true
    if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
        systemctl daemon-reload >/dev/null 2>&1 || true
        systemctl reset-failed dualsense-linux-perms.service >/dev/null 2>&1 || true
    fi
}

uninstall() {
    if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
        systemctl disable --now ds5hub-linux-perms.service >/dev/null 2>&1 || true
    fi
    rm -f "$SERVICE" "$UDEV_RULE" "$PERMS_SCRIPT" "$HID_DRIVER_HELPER" \
        "$SUDOERS_FILE" "$MODULES_CONF" "$STATE_FILE"
    rmdir "$STATE_DIR" 2>/dev/null || true
    if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
        systemctl daemon-reload >/dev/null 2>&1 || true
        systemctl reset-failed ds5hub-linux-perms.service >/dev/null 2>&1 || true
    fi
    # Return vhci sysfs attributes to their kernel default (root-only).
    for f in /sys/devices/platform/vhci_hcd.*/attach \
             /sys/devices/platform/vhci_hcd.*/detach; do
        [ -e "$f" ] || continue
        chown root "$f" 2>/dev/null || true
        chmod 200 "$f" 2>/dev/null || true
    done
    restore_legacy_hid_perms
    remove_legacy_setup
    run_udevadm udevadm control --reload-rules
    run_udevadm udevadm trigger --action=change --subsystem-match=hidraw
    run_udevadm udevadm trigger --action=change --subsystem-match=input
    run_udevadm udevadm settle
    echo "DS5Hub Linux root setup removed."
}

if [ "${1:-}" = "--uninstall" ]; then
    uninstall
    exit 0
elif [ -n "${1:-}" ]; then
    echo "Usage: sudo $0 [--uninstall]" >&2
    exit 2
fi

TARGET_USER=""
if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != root ]; then
    TARGET_USER="$SUDO_USER"
fi
if [ -z "$TARGET_USER" ]; then
    case "${PKEXEC_UID:-}" in
        ''|*[!0-9]*|0) ;;
        *) TARGET_USER="$(id -nu -- "$PKEXEC_UID" 2>/dev/null || true)" ;;
    esac
fi
if [ -z "$TARGET_USER" ]; then
    case "${SUDO_UID:-}" in
        ''|*[!0-9]*|0) ;;
        *) TARGET_USER="$(id -nu -- "$SUDO_UID" 2>/dev/null || true)" ;;
    esac
fi
if [ -z "$TARGET_USER" ] && [ -n "${DS5_USER:-}" ]; then
    TARGET_USER="$DS5_USER"
fi
if [ -z "$TARGET_USER" ] || [ "$TARGET_USER" = root ] \
        || ! id -- "$TARGET_USER" >/dev/null 2>&1; then
    echo "setup_root.sh: cannot determine the desktop user;" \
         "run with sudo from that user (or set DS5_USER=name)" >&2
    exit 1
fi
case "$TARGET_USER" in
    -*|[0-9]*|*[!A-Za-z0-9._-]*)
        echo "setup_root.sh: unsupported user name: $TARGET_USER" >&2
        exit 1
        ;;
esac
TARGET_UID="$(id -u -- "$TARGET_USER" 2>/dev/null || true)"
case "$TARGET_UID" in
    ''|*[!0-9]*)
        echo "setup_root.sh: cannot determine UID for user: $TARGET_USER" >&2
        exit 1
        ;;
esac
if [ "$TARGET_UID" -eq 0 ]; then
    echo "setup_root.sh: refusing to grant permissions to root/unknown user" >&2
    exit 1
fi
if [ "$TARGET_UID" -lt 1000 ]; then
    echo "setup_root.sh: refusing system account with UID < 1000: $TARGET_USER ($TARGET_UID)" >&2
    exit 1
fi
# Reject system accounts that use a non-login shell.  getent is preferred;
# fall back to the local account database (or DS5_ACCOUNT_DB for tests).
TARGET_ACCOUNT_LINE=""
if command -v getent >/dev/null 2>&1; then
    TARGET_ACCOUNT_LINE="$(getent passwd "$TARGET_USER" 2>/dev/null | head -n 1 || true)"
fi
if [ -z "$TARGET_ACCOUNT_LINE" ]; then
    account_db="${DS5_ACCOUNT_DB:-${DS5_PASSWD_FILE:-/etc/passwd}}"
    if [ -r "$account_db" ]; then
        TARGET_ACCOUNT_LINE="$(awk -F: -v u="$TARGET_USER" \
            '$1 == u { print; exit }' "$account_db" 2>/dev/null || true)"
    fi
fi
if [ -n "$TARGET_ACCOUNT_LINE" ]; then
    TARGET_ACCOUNT_UID=""
    IFS=: read -r _acct_name _acct_field2 TARGET_ACCOUNT_UID _acct_rest <<EOF
$TARGET_ACCOUNT_LINE
EOF
    case "$TARGET_ACCOUNT_UID" in
        ''|*[!0-9]*) ;;
        *)
            if [ "$TARGET_ACCOUNT_UID" != "$TARGET_UID" ]; then
                echo "setup_root.sh: account database UID mismatch for user $TARGET_USER (id=$TARGET_UID, db=$TARGET_ACCOUNT_UID)" >&2
                exit 1
            fi
            if [ "$TARGET_ACCOUNT_UID" -lt 1000 ]; then
                echo "setup_root.sh: refusing system account with UID < 1000: $TARGET_USER ($TARGET_ACCOUNT_UID)" >&2
                exit 1
            fi
            ;;
    esac
    TARGET_SHELL="${TARGET_ACCOUNT_LINE##*:}"
    TARGET_SHELL_NAME="${TARGET_SHELL##*/}"
    case "$TARGET_SHELL_NAME" in
        nologin|false)
            echo "setup_root.sh: refusing system account with non-login shell: $TARGET_USER ($TARGET_SHELL)" >&2
            exit 1
            ;;
    esac
fi

if ! command -v modprobe >/dev/null 2>&1; then
    echo "setup_root.sh: modprobe not found (install kmod)" >&2
    exit 1
fi
if ! modprobe vhci-hcd 2>/dev/null; then
    kernel="$(uname -r 2>/dev/null || echo '<内核版本>')"
    echo "setup_root.sh: cannot load vhci-hcd." >&2
    echo "  Debian/Ubuntu: sudo apt install linux-modules-extra-$kernel" >&2
    echo "  Fedora:        sudo dnf install kernel-modules-extra" >&2
    echo "  Then rerun this script (or the AppImage's --setup-root)." >&2
    exit 1
fi
if ! modprobe hid_playstation 2>/dev/null; then
    echo "warning: could not load hid_playstation (built-in or missing)" >&2
fi
if ! modprobe hid_generic 2>/dev/null; then
    echo "warning: could not load hid_generic (built-in or missing);" \
         "蓝牙桥接需要 hid-generic 驱动切换物理手柄" >&2
fi
restore_legacy_hid_perms

if [ -L /usr/local/libexec ] \
        || { [ -e /usr/local/libexec ] && [ ! -d /usr/local/libexec ]; }; then
    echo "setup_root.sh: /usr/local/libexec is not a real directory" >&2
    exit 1
fi
mkdir -p /usr/local/libexec
libexec_owner="$(stat -c %u /usr/local/libexec 2>/dev/null || true)"
if [ "$libexec_owner" != 0 ]; then
    echo "setup_root.sh: /usr/local/libexec must be owned by root" >&2
    exit 1
fi
chmod 755 /usr/local/libexec || true

mkdir -p /etc/modules-load.d
rm -f "$MODULES_CONF"
printf 'vhci-hcd\nhid_playstation\nhid_generic\n' > "$MODULES_CONF"
chmod 644 "$MODULES_CONF"

helper_tmp="$(mktemp /usr/local/libexec/.ds5hub-linux-perms.XXXXXX)"
cat > "$helper_tmp" <<'EOS'
#!/bin/sh
# Make vhci-hcd attach/detach attributes writable by the configured desktop
# user; keep global HID driver attributes root-only.
umask 022
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH
TARGET_USER='@TARGET_USER@'
rc=0
found=0
for f in /sys/devices/platform/vhci_hcd.*/attach \
         /sys/devices/platform/vhci_hcd.*/detach; do
    [ -e "$f" ] || continue
    found=1
    if chown -- "$TARGET_USER" "$f" 2>/dev/null && chmod 600 "$f" 2>/dev/null; then
        :
    else
        rc=1
    fi
done
[ "$found" -eq 1 ] || rc=0
# Global HID driver attributes and the hid module parameter must stay
# root-only; repair any legacy user-writable ownership.
for f in /sys/bus/hid/drivers/playstation/unbind \
         /sys/bus/hid/drivers/playstation/bind \
         /sys/bus/hid/drivers/hid-generic/unbind \
         /sys/bus/hid/drivers/hid-generic/bind; do
    [ -e "$f" ] || continue
    if chown root:root "$f" 2>/dev/null && chmod 200 "$f" 2>/dev/null; then
        :
    else
        rc=1
    fi
done
f=/sys/module/hid/parameters/ignore_special_drivers
if [ -e "$f" ]; then
    if chown root:root "$f" 2>/dev/null && chmod 600 "$f" 2>/dev/null; then
        :
    else
        rc=1
    fi
fi
exit $rc
EOS
sed -i "s/@TARGET_USER@/$TARGET_USER/" "$helper_tmp"
chmod 755 "$helper_tmp"
mv -f "$helper_tmp" "$PERMS_SCRIPT"

helper_hid_tmp="$(mktemp /usr/local/libexec/.ds5hub-linux-hid-driver.XXXXXX)"
cat > "$helper_hid_tmp" <<'EOS'
#!/bin/sh
# Strict root helper: switch a Bluetooth DualSense between hid-generic and
# hid-playstation. Global HID sysfs attributes are never exposed to users.
# Usage: ds5hub-linux-hid-driver switch <hid_id> generic|playstation
set -eu
LC_ALL=C
export LC_ALL
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH

DEVICES_DIR=/sys/bus/hid/devices
DRIVERS_DIR=/sys/bus/hid/drivers
IGNORE_PARAM=/sys/module/hid/parameters/ignore_special_drivers

fail() {
    printf '%s\n' "ds5hub-linux-hid-driver: $*" >&2
    exit 1
}

[ "$#" -eq 3 ] || fail "usage: $0 switch <hid_id> generic|playstation"
[ "$1" = "switch" ] || fail "unsupported action: $1"
hid_id=$2
mode=$3

case "$hid_id" in
    0005:054C:0CE6.*|0005:054C:0DF2.*)
        suffix=${hid_id#*.}
        case "$suffix" in
            ''|*[!0-9A-Fa-f]*) fail "invalid hid_id: $hid_id" ;;
        esac
        ;;
    *) fail "invalid hid_id: $hid_id" ;;
esac

case "$hid_id" in
    0005:054C:0CE6.*) expected_hid_id=0005:0000054C:00000CE6 ;;
    0005:054C:0DF2.*) expected_hid_id=0005:0000054C:00000DF2 ;;
esac

case "$mode" in
    generic|playstation) ;;
    *) fail "invalid mode: $mode" ;;
esac

dev_dir=$DEVICES_DIR/$hid_id
[ -d "$dev_dir" ] || fail "HID device not found: $hid_id"
uevent=$dev_dir/uevent
[ -f "$uevent" ] && [ -r "$uevent" ] || fail "cannot read $uevent"

actual_hid_id=
while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
        HID_ID=*) actual_hid_id=${line#HID_ID=} ;;
    esac
done < "$uevent"
cr=$(printf '\r')
actual_hid_id=${actual_hid_id%"$cr"}
[ "$actual_hid_id" = "$expected_hid_id" ] ||
    fail "HID_ID mismatch for $hid_id: ${actual_hid_id:-<missing>}"

[ "$(id -u)" -eq 0 ] || fail "must be run as root"

is_bound() {
    p=$DRIVERS_DIR/$1/$hid_id
    [ -L "$p" ] || [ -e "$p" ]
}

if [ "$mode" = "generic" ]; then
    [ -d "$DRIVERS_DIR/hid-generic" ] ||
        fail "hid-generic driver directory not found: $DRIVERS_DIR/hid-generic (module hid_generic not loaded; load it with: modprobe hid_generic, then rerun setup_root.sh)"
else
    [ -d "$DRIVERS_DIR/playstation" ] ||
        fail "playstation driver directory not found: $DRIVERS_DIR/playstation (module hid_playstation not loaded; load it with: modprobe hid_playstation, then rerun setup_root.sh)"
fi

if [ "$mode" = "generic" ] && is_bound hid-generic; then
    exit 0
fi
if [ "$mode" = "playstation" ] && is_bound playstation; then
    exit 0
fi

[ -f "$IGNORE_PARAM" ] && [ -r "$IGNORE_PARAM" ] ||
    fail "cannot read $IGNORE_PARAM"
if ! IFS= read -r original_param < "$IGNORE_PARAM"; then
    fail "cannot read $IGNORE_PARAM"
fi
original_param=$(printf '%s' "$original_param" | tr -d '\r\n')
[ -n "$original_param" ] || original_param=0

param_dirty=0
unbound_playstation=0
unbound_generic=0

restore_param() {
    if [ "$param_dirty" -eq 1 ]; then
        if ! printf '%s\n' "$original_param" > "$IGNORE_PARAM" 2>/dev/null; then
            printf '%s\n' "ds5hub-linux-hid-driver: failed to restore $IGNORE_PARAM" >&2
            return 1
        fi
        param_dirty=0
    fi
    return 0
}

rollback_playstation() {
    if [ "$unbound_playstation" -eq 1 ]; then
        unbound_playstation=0
        if [ -e "$DRIVERS_DIR/playstation/bind" ]; then
            if ! printf '%s\n' "$hid_id" > "$DRIVERS_DIR/playstation/bind" 2>/dev/null; then
                printf '%s\n' "ds5hub-linux-hid-driver: failed to restore playstation driver" >&2
                return 1
            fi
        fi
    fi
    return 0
}

rollback_generic() {
    if [ "$unbound_generic" -eq 1 ]; then
        unbound_generic=0
        if [ -e "$DRIVERS_DIR/hid-generic/bind" ]; then
            if ! printf '%s\n' "$hid_id" > "$DRIVERS_DIR/hid-generic/bind" 2>/dev/null; then
                printf '%s\n' "ds5hub-linux-hid-driver: failed to restore hid-generic driver" >&2
                return 1
            fi
        fi
    fi
    return 0
}

cleanup() {
    rc=$?
    restore_param || true
    if [ "$rc" -ne 0 ]; then
        rollback_playstation || true
        rollback_generic || true
    fi
    return "$rc"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

write_attr() {
    attr=$1
    value=$2
    [ -e "$attr" ] || fail "sysfs attribute not found: $attr"
    if ! printf '%s\n' "$value" > "$attr"; then
        fail "failed to write $attr"
    fi
}

if [ "$mode" = "generic" ]; then
    if is_bound playstation; then
        write_attr "$DRIVERS_DIR/playstation/unbind" "$hid_id"
        unbound_playstation=1
    fi
    param_dirty=1
    write_attr "$IGNORE_PARAM" 1
    write_attr "$DRIVERS_DIR/hid-generic/bind" "$hid_id"
    unbound_playstation=0
    restore_param || fail "failed to restore $IGNORE_PARAM"
    exit 0
fi

# mode == playstation
if [ "$original_param" != "0" ]; then
    param_dirty=1
    write_attr "$IGNORE_PARAM" 0
fi
if is_bound hid-generic; then
    write_attr "$DRIVERS_DIR/hid-generic/unbind" "$hid_id"
    unbound_generic=1
fi
write_attr "$DRIVERS_DIR/playstation/bind" "$hid_id"
unbound_generic=0
restore_param || fail "failed to restore $IGNORE_PARAM"
exit 0
EOS
chown root:root "$helper_hid_tmp"
chmod 755 "$helper_hid_tmp"
mv -f "$helper_hid_tmp" "$HID_DRIVER_HELPER"

# Apply immediately; rerunning this script always repairs the attributes.
"$PERMS_SCRIPT" || true

mkdir -p /etc/udev/rules.d
rm -f "$UDEV_RULE"
cat > "$UDEV_RULE" <<'EOS'
# ds5hub-linux-perms-rule-version=4
# Reapply vhci/HID sysfs permissions when modules load or HID devices appear.
ACTION=="add", SUBSYSTEM=="module", KERNEL=="vhci_hcd", RUN+="/usr/local/libexec/ds5hub-linux-perms.sh"
ACTION=="add", SUBSYSTEM=="module", KERNEL=="hid", RUN+="/usr/local/libexec/ds5hub-linux-perms.sh"
ACTION=="add", SUBSYSTEM=="module", KERNEL=="hid_playstation", RUN+="/usr/local/libexec/ds5hub-linux-perms.sh"
ACTION=="add", SUBSYSTEM=="module", KERNEL=="hid_generic", RUN+="/usr/local/libexec/ds5hub-linux-perms.sh"
ACTION=="add", SUBSYSTEM=="hid", RUN+="/usr/local/libexec/ds5hub-linux-perms.sh"
ACTION=="bind", SUBSYSTEM=="hid", RUN+="/usr/local/libexec/ds5hub-linux-perms.sh"
# DualSense (054c:0ce6) and DualSense Edge (054c:0df2), USB and Bluetooth.
# KERNELS matches the HID device name (0003/0005:054C:0CE6.* or ...0DF2.*)
# in the parent chain of both /dev/hidraw* and /dev/input/event* nodes.
# Make libinput ignore the physical/virtual controller event nodes (both
# Bluetooth 0005 and USB/virtual USB 0003); hidraw/js game access is untouched.
SUBSYSTEM=="input", KERNEL=="event*", KERNELS=="*054C:0CE6*", ENV{LIBINPUT_IGNORE_DEVICE}="1"
SUBSYSTEM=="input", KERNEL=="event*", KERNELS=="*054C:0DF2*", ENV{LIBINPUT_IGNORE_DEVICE}="1"
# USB/virtual DualSense (0003:) hidraw/input nodes get the uaccess ACL.
SUBSYSTEM=="hidraw", KERNELS=="0003:054C:0CE6.*", MODE="0660", TAG+="uaccess"
SUBSYSTEM=="hidraw", KERNELS=="0003:054C:0DF2.*", MODE="0660", TAG+="uaccess"
SUBSYSTEM=="input", KERNELS=="0003:054C:0CE6.*", MODE="0660", TAG+="uaccess"
SUBSYSTEM=="input", KERNELS=="0003:054C:0DF2.*", MODE="0660", TAG+="uaccess"
# Bluetooth DualSense/Edge (0005:) nodes are owned by the desktop user only
# (no uaccess tag) so the bridge can chmod 0000 while active and restore
# access on stop (hides the physical controller from Steam/SDL/browser
# duplicate input).
SUBSYSTEM=="hidraw", KERNELS=="0005:054C:0CE6.*", OWNER="@TARGET_USER@", MODE="0600"
SUBSYSTEM=="hidraw", KERNELS=="0005:054C:0DF2.*", OWNER="@TARGET_USER@", MODE="0600"
SUBSYSTEM=="input", KERNELS=="0005:054C:0CE6.*", OWNER="@TARGET_USER@", MODE="0600"
SUBSYSTEM=="input", KERNELS=="0005:054C:0DF2.*", OWNER="@TARGET_USER@", MODE="0600"
EOS
sed -i "s/@TARGET_USER@/$TARGET_USER/g" "$UDEV_RULE"
chmod 644 "$UDEV_RULE"
run_udevadm udevadm control --reload-rules
run_udevadm udevadm trigger --action=change --subsystem-match=hidraw
run_udevadm udevadm trigger --action=change --subsystem-match=input
run_udevadm udevadm settle

mkdir -p /etc/sudoers.d
sudoers_tmp="$(mktemp /etc/sudoers.d/.ds5hub-linux-hid-driver.XXXXXX)"
cat > "$sudoers_tmp" <<EOS
# Strict helper for switching the Bluetooth DualSense HID driver.
$TARGET_USER ALL=(root) NOPASSWD: /usr/local/libexec/ds5hub-linux-hid-driver *
EOS
chown root:root "$sudoers_tmp"
chmod 440 "$sudoers_tmp"
if command -v visudo >/dev/null 2>&1; then
    if ! visudo -cf "$sudoers_tmp" >/dev/null 2>&1; then
        rm -f "$sudoers_tmp"
        echo "setup_root.sh: generated sudoers rule failed validation" >&2
        exit 1
    fi
fi
mv -f "$sudoers_tmp" "$SUDOERS_FILE"

if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
    rm -f "$SERVICE"
    cat > "$SERVICE" <<EOS
[Unit]
Description=Grant the desktop user access to DualSense vhci-hcd sysfs attributes
After=systemd-udevd.service local-fs.target systemd-modules-load.service
Wants=systemd-udevd.service

[Service]
Type=oneshot
ExecStart=$PERMS_SCRIPT
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOS
    chmod 644 "$SERVICE"
    systemctl daemon-reload
    systemctl enable ds5hub-linux-perms.service
    systemctl restart ds5hub-linux-perms.service
else
    echo "warning: systemd not detected; vhci permissions are applied now" \
         "and by udev on device/module events, but no boot service was installed." >&2
fi

# Write a root-owned read-only state marker after every component has been
# installed successfully.  Unprivileged diagnostics can read this marker even
# when /etc/sudoers.d is root-only (0750 root:root), confirming the sudoers
# drop-in without weakening the actual-content check when it is readable.
if [ -L "$STATE_DIR" ] || { [ -e "$STATE_DIR" ] && [ ! -d "$STATE_DIR" ]; }; then
    echo "setup_root.sh: $STATE_DIR is not a real directory" >&2
    exit 1
fi
mkdir -p "$STATE_DIR"
state_dir_owner="$(stat -c %u "$STATE_DIR" 2>/dev/null || true)"
if [ "$state_dir_owner" != 0 ]; then
    echo "setup_root.sh: $STATE_DIR must be owned by root" >&2
    exit 1
fi
chown root:root "$STATE_DIR"
chmod 755 "$STATE_DIR"
state_tmp="$(mktemp "$STATE_DIR/.permissions-state.XXXXXX")"
cat > "$state_tmp" <<EOS
FORMAT=$PERMISSIONS_STATE_VERSION
UDEV_RULE_VERSION=4
UDEV_RULE=$UDEV_RULE
PERMS_HELPER=$PERMS_SCRIPT
HID_DRIVER_HELPER=$HID_DRIVER_HELPER
SUDOERS=$SUDOERS_FILE
EOS
chown root:root "$state_tmp"
chmod 644 "$state_tmp"
mv -f "$state_tmp" "$STATE_FILE"

# Only remove the old dualsense-linux setup after the new helpers/rules have
# been fully installed and validated, so a failed upgrade leaves the previous
# working configuration intact.
remove_legacy_setup
run_udevadm udevadm control --reload-rules

echo "DualSense access configured for user: $TARGET_USER"
echo "permissions:"
ls -l /sys/devices/platform/vhci_hcd.*/attach \
      /sys/devices/platform/vhci_hcd.*/detach 2>/dev/null || true
