#!/bin/sh
# Root setup for DualSense Linux:
#  * load vhci-hcd + hid-playstation (and persist via modules-load.d)
#  * give the desktop user access to DualSense / DualSense Edge hidraw and
#    evdev nodes (VID 054c, PIDs 0ce6 / 0df2) via udev uaccess ACLs
#  * give the desktop user ownership of the vhci-hcd attach/detach and the
#    playstation/hid-generic bind/unbind sysfs attributes (kept across reboots
#    / module reloads by a udev rule and a systemd oneshot service)
#
# Usage: sudo tools/setup_root.sh [--uninstall]
# The desktop user is taken from $SUDO_USER / $PKEXEC_UID / $SUDO_UID / $DS5_USER.
set -e
umask 022
LC_ALL=C
export LC_ALL
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH

MODULES_CONF=/etc/modules-load.d/dualsense-linux.conf
UDEV_RULE=/etc/udev/rules.d/60-dualsense-linux-perms.rules
PERMS_SCRIPT=/usr/local/libexec/dualsense-linux-perms.sh
SERVICE=/etc/systemd/system/dualsense-linux-perms.service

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
    # Older versions of this script made these hid driver attributes 0666;
    # restore them to the kernel default (root-only) on install and uninstall.
    for f in /sys/bus/hid/drivers/playstation/unbind \
             /sys/bus/hid/drivers/playstation/bind \
             /sys/bus/hid/drivers/hid-generic/unbind \
             /sys/bus/hid/drivers/hid-generic/bind; do
        [ -e "$f" ] || continue
        chown root "$f" 2>/dev/null || true
        chmod 200 "$f" 2>/dev/null || true
    done
}

uninstall() {
    if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
        systemctl disable --now dualsense-linux-perms.service >/dev/null 2>&1 || true
        systemctl daemon-reload >/dev/null 2>&1 || true
    fi
    rm -f "$SERVICE" "$UDEV_RULE" "$PERMS_SCRIPT" "$MODULES_CONF"
    # Return vhci sysfs attributes to their kernel default (root-only).
    for f in /sys/devices/platform/vhci_hcd.*/attach \
             /sys/devices/platform/vhci_hcd.*/detach; do
        [ -e "$f" ] || continue
        chown root "$f" 2>/dev/null || true
        chmod 200 "$f" 2>/dev/null || true
    done
    restore_legacy_hid_perms
    run_udevadm udevadm control --reload-rules
    run_udevadm udevadm trigger --action=change --subsystem-match=hidraw
    run_udevadm udevadm trigger --action=change --subsystem-match=input
    run_udevadm udevadm settle
    echo "DualSense Linux root setup removed."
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
if [ -z "$TARGET_UID" ] || [ "$TARGET_UID" = 0 ]; then
    echo "setup_root.sh: refusing to grant permissions to root/unknown user" >&2
    exit 1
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
printf 'vhci-hcd\nhid_playstation\n' > "$MODULES_CONF"
chmod 644 "$MODULES_CONF"

helper_tmp="$(mktemp /usr/local/libexec/.dualsense-linux-perms.XXXXXX)"
cat > "$helper_tmp" <<'EOS'
#!/bin/sh
# Make vhci-hcd attach/detach and DualSense HID driver bind/unbind
# attributes writable by the configured desktop user.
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
# Only the four playstation / hid-generic driver attributes are user-writable;
# do not open any other HID driver attributes.
found=0
for f in /sys/bus/hid/drivers/playstation/unbind \
         /sys/bus/hid/drivers/playstation/bind \
         /sys/bus/hid/drivers/hid-generic/unbind \
         /sys/bus/hid/drivers/hid-generic/bind; do
    [ -e "$f" ] || continue
    found=1
    if chown -- "$TARGET_USER" "$f" 2>/dev/null && chmod 600 "$f" 2>/dev/null; then
        :
    else
        rc=1
    fi
done
[ "$found" -eq 1 ] || rc=0
exit $rc
EOS
sed -i "s/@TARGET_USER@/$TARGET_USER/" "$helper_tmp"
chmod 755 "$helper_tmp"
mv -f "$helper_tmp" "$PERMS_SCRIPT"

# Apply immediately; rerunning this script always repairs the attributes.
"$PERMS_SCRIPT" || true

mkdir -p /etc/udev/rules.d
rm -f "$UDEV_RULE"
cat > "$UDEV_RULE" <<'EOS'
# dualsense-linux-perms-rule-version=2
# Reapply vhci/HID sysfs ownership when modules load or HID devices appear.
ACTION=="add", SUBSYSTEM=="module", KERNEL=="vhci_hcd", RUN+="/usr/local/libexec/dualsense-linux-perms.sh"
ACTION=="add", SUBSYSTEM=="module", KERNEL=="hid_playstation", RUN+="/usr/local/libexec/dualsense-linux-perms.sh"
ACTION=="add", SUBSYSTEM=="module", KERNEL=="hid_generic", RUN+="/usr/local/libexec/dualsense-linux-perms.sh"
ACTION=="add", SUBSYSTEM=="hid", RUN+="/usr/local/libexec/dualsense-linux-perms.sh"
ACTION=="bind", SUBSYSTEM=="hid", RUN+="/usr/local/libexec/dualsense-linux-perms.sh"
# DualSense (054c:0ce6) and DualSense Edge (054c:0df2), USB and Bluetooth.
# KERNELS matches the HID device name (0003/0005:054C:0CE6.* or ...0DF2.*)
# in the parent chain of both /dev/hidraw* and /dev/input/event* nodes.
# Make libinput ignore the physical/virtual controller event nodes (both
# Bluetooth 0005 and USB/virtual USB 0003); hidraw/js game access is untouched.
SUBSYSTEM=="input", KERNEL=="event*", KERNELS=="*054C:0CE6*", ENV{LIBINPUT_IGNORE_DEVICE}="1"
SUBSYSTEM=="input", KERNEL=="event*", KERNELS=="*054C:0DF2*", ENV{LIBINPUT_IGNORE_DEVICE}="1"
SUBSYSTEM=="hidraw", KERNELS=="*054C:0CE6*", MODE="0660", TAG+="uaccess"
SUBSYSTEM=="hidraw", KERNELS=="*054C:0DF2*", MODE="0660", TAG+="uaccess"
SUBSYSTEM=="input", KERNELS=="*054C:0CE6*", MODE="0660", TAG+="uaccess"
SUBSYSTEM=="input", KERNELS=="*054C:0DF2*", MODE="0660", TAG+="uaccess"
# Bluetooth DualSense/Edge nodes are owned by the desktop user so the bridge
# can chmod 0000 while active and restore access on stop (hides the physical
# controller from Steam/SDL/browser duplicate input). USB/virtual nodes stay
# on the uaccess rule above.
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
    systemctl enable dualsense-linux-perms.service
    systemctl restart dualsense-linux-perms.service
else
    echo "warning: systemd not detected; vhci permissions are applied now" \
         "and by udev on device/module events, but no boot service was installed." >&2
fi

echo "DualSense access configured for user: $TARGET_USER"
echo "permissions:"
ls -l /sys/devices/platform/vhci_hcd.*/attach \
      /sys/devices/platform/vhci_hcd.*/detach 2>/dev/null || true
