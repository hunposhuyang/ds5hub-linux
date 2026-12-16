#!/bin/sh
# Root setup: load vhci-hcd and hid-playstation and make their attach/detach
# plus the hid driver bind/unbind attributes writable for the desktop user.
# Installs a boot service and a udev rule so the permissions survive reboots
# and driver (re)loads (the kernel recreates those attributes as 0200 root).
set -e

modprobe vhci-hcd
if ! modprobe hid_playstation 2>/dev/null; then
    echo "warning: could not load hid_playstation (built-in or missing)" >&2
fi

mkdir -p /etc/modules-load.d
printf 'vhci-hcd\nhid_playstation\n' > /etc/modules-load.d/dualsense-linux.conf

mkdir -p /usr/local/libexec
cat > /usr/local/libexec/dualsense-linux-perms.sh <<'EOS'
#!/bin/sh
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH
rc=0
for f in \
    /sys/devices/platform/vhci_hcd.0/attach \
    /sys/devices/platform/vhci_hcd.0/detach \
    /sys/bus/hid/drivers/playstation/unbind \
    /sys/bus/hid/drivers/playstation/bind \
    /sys/bus/hid/drivers/hid-generic/unbind \
    /sys/bus/hid/drivers/hid-generic/bind; do
    if [ -e "$f" ]; then
        chmod 666 "$f" || rc=1
    fi
done
exit $rc
EOS
chmod 755 /usr/local/libexec/dualsense-linux-perms.sh

# Apply immediately; rerunning this script always repairs the attributes.
/usr/local/libexec/dualsense-linux-perms.sh

mkdir -p /etc/udev/rules.d
cat > /etc/udev/rules.d/60-dualsense-linux-perms.rules <<'EOS'
# Driver module (re)loads recreate hid driver bind/unbind attributes root-only.
# Reopen them whenever a HID device appears/binds or the driver module loads.
ACTION=="add", SUBSYSTEM=="hid", RUN+="/usr/local/libexec/dualsense-linux-perms.sh"
ACTION=="bind", SUBSYSTEM=="hid", RUN+="/usr/local/libexec/dualsense-linux-perms.sh"
ACTION=="add", SUBSYSTEM=="module", KERNEL=="hid_playstation", RUN+="/usr/local/libexec/dualsense-linux-perms.sh"
# Give the desktop user access to all DualSense evdev nodes. Systemd only
# tags the joystick node; the motion-sensor and touchpad nodes need ACLs too
# so the bridge can grab the duplicates.
ACTION!="remove", SUBSYSTEM=="input", ATTRS{name}=="DualSense Wireless Controller*", TAG+="uaccess"
EOS
udevadm control --reload-rules 2>/dev/null || true
udevadm trigger --action=change --subsystem-match=input 2>/dev/null || true
udevadm settle 2>/dev/null || true

cat > /etc/systemd/system/dualsense-linux-perms.service <<'EOS'
[Unit]
Description=Open DualSense vhci-hcd/hid sysfs attributes for the desktop user
After=systemd-udevd.service local-fs.target systemd-modules-load.service
Wants=systemd-udevd.service

[Service]
Type=oneshot
ExecStart=/usr/local/libexec/dualsense-linux-perms.sh
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOS

systemctl daemon-reload
systemctl enable dualsense-linux-perms.service
systemctl restart dualsense-linux-perms.service

echo "permissions:"
ls -l \
    /sys/devices/platform/vhci_hcd.0/attach \
    /sys/devices/platform/vhci_hcd.0/detach \
    /sys/bus/hid/drivers/playstation/unbind \
    /sys/bus/hid/drivers/playstation/bind \
    /sys/bus/hid/drivers/hid-generic/unbind \
    /sys/bus/hid/drivers/hid-generic/bind 2>/dev/null || true
