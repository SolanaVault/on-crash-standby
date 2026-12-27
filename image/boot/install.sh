#!/bin/bash
# run once while the image is built: packages, user, helper, services. No keys, no settings of the operator.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
DEBIAN_FRONTEND=noninteractive apt-get -qq install -y lvm2 xfsprogs curl rustc python3-boto3 python3-cryptography >/dev/null
id firedancer >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin firedancer
rustc -O -o /opt/ocs/snapfan "$here/../helper/snapfan.rs"
install -d /opt/ocs/boot; install -m 755 "$here/ocs-boot" "$here/ocs_agent.py" /opt/ocs/boot/; install -m 644 "$here/firedancer.toml.in" /opt/ocs/boot/
install -m 644 "$here"/ocs-*.service /etc/systemd/system/; systemctl daemon-reload; systemctl enable -q ocs-boot.service ocs-agent.service
# The image needs no cloud-init: faster, and nobody who can start a server can run commands on it through user data.
install -m 644 "$here/10-ocs.network" /etc/systemd/network/; rm -f /etc/netplan/*.yaml; systemctl enable -q systemd-networkd
touch /etc/cloud/cloud-init.disabled
systemctl mask -q ssh.service ssh.socket unattended-upgrades.service apt-daily.timer apt-daily-upgrade.timer snapd.service snapd.socket snapd.seeded.service systemd-networkd-wait-online.service
# Reserve Firedancer's memory while the kernel starts: takes about 2 s there, 18 s later on. "configure" adds what is missing.
# shellcheck disable=SC2016
echo 'GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT hugepagesz=1G hugepages=139 hugepagesz=2M hugepages=3974"' > /etc/default/grub.d/99-ocs.cfg
update-grub >/dev/null 2>&1; grep -q 'hugepages=139' /boot/grub/grub.cfg
