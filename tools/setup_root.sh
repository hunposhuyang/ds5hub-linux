#!/bin/sh
# One-time root setup: load vhci-hcd and make its attach/detach plus the
# hid-playstation/hid-generic unbind/bind attributes writable for the desktop
# user. Installs a boot service so the permissions survive reboots.
set -e

modprobe vhci-hcd

mkdir -p /etc/modules-load.d
printf 'vhci-hcd\n' > /etc/modules-load.d/dualsense-linux.conf

mkdir -p /usr/local/libexec
cat > /usr/local/libexec/dualsense-linux-perms.sh <<'EOS'
#!/bin/sh
for f in \
    /sys/devices/platform/vhci_hcd.0/attach \
    /sys/devices/platform/vhci_hcd.0/detach \
    /sys/bus/hid/drivers/playstation/unbind \
    /sys/bus/hid/drivers/playstation/bind \
    /sys/bus/hid/drivers/hid-generic/unbind \
    /sys/bus/hid/drivers/hid-generic/bind; do
    [ -e "$f" ] && chmod 666 "$f"
done
exit 0
EOS
chmod 755 /usr/local/libexec/dualsense-linux-perms.sh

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
systemctl enable --now dualsense-linux-perms.service

echo "permissions:"
ls -l \
    /sys/devices/platform/vhci_hcd.0/attach \
    /sys/devices/platform/vhci_hcd.0/detach \
    /sys/bus/hid/drivers/playstation/unbind \
    /sys/bus/hid/drivers/playstation/bind \
    /sys/bus/hid/drivers/hid-generic/unbind \
    /sys/bus/hid/drivers/hid-generic/bind 2>/dev/null || true
