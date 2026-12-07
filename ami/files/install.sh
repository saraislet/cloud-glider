#!/bin/bash
# Runs on the disposable ARM64 builder, before copying to the target disk.
set -euo pipefail
: "${DAEMON_SHA256:?}" "${SOURCE_COMMIT:?}"
test "$(uname -m)" = aarch64
. /etc/os-release
test "$ID" = ubuntu && test "$VERSION_ID" = 24.04
if cloud-init status --wait --long; then
  :
else
  rc=$?
  tail -n 150 /var/log/cloud-init-output.log >&2
  exit "$rc"
fi
# Use the Ubuntu ports HTTPS endpoint; regional EC2 mirrors may not serve HTTPS.
# Preserve suites, components, and Signed-By settings in the deb822 source file.
sed -E -i 's|https?://([a-z0-9-]+\.)?ec2\.ports\.ubuntu\.com/ubuntu-ports/?|https://ports.ubuntu.com/ubuntu-ports|g; s|http://ports\.ubuntu\.com/ubuntu-ports|https://ports.ubuntu.com/ubuntu-ports|g' /etc/apt/sources.list.d/ubuntu.sources
systemctl stop apt-daily.timer apt-daily-upgrade.timer
export DEBIAN_FRONTEND=noninteractive
export PIP_NO_CACHE_DIR=1
apt-get -o APT::Update::Error-Mode=any update
apt-get -o DPkg::Lock::Timeout=120 install -y --no-install-recommends systemd-resolved systemd-timesyncd iproute2 ca-certificates \
  curl rsync gdisk parted dosfstools e2fsprogs grub-efi-arm64-bin linux-aws
cd /tmp/glider-image
printf '%s  daemon.tar.gz\n' "$DAEMON_SHA256" | sha256sum -c -
# Reject a source image that already contains AWS CLI.
if command -v aws >/dev/null 2>&1 || [ -e /usr/local/aws-cli ]; then
  echo 'Baked source AMI must not contain AWS CLI' >&2
  exit 1
fi
install -d -m 0750 /opt/cloud-glider /etc/cloud-glider /var/lib/cloud-glider
# Only two regular native executables may be extracted from the approved archive.
mapfile -t members < <(tar -tzf daemon.tar.gz)
test "${#members[@]}" -eq 2
diff <(printf '%s\n' "${members[@]}" | sort) <(printf '%s\n' bin/cloud-glider-boot bin/cloud-glider-go)
test "$(tar -tvzf daemon.tar.gz | awk 'substr($0,1,1) != "-" {bad++} END {print bad+0}')" = 0
tar --extract --gzip --file daemon.tar.gz --directory /opt/cloud-glider --no-same-owner
install -m 0644 daemon.tar.gz /opt/cloud-glider/daemon.tar.gz
/opt/cloud-glider/bin/cloud-glider-go --contract-smoke
install -m 0644 cloud-glider.service cloud-glider-bootstrap.service /etc/systemd/system/
install -d -m 0755 /etc/systemd/network
install -m 0644 90-cloud-glider.network /etc/systemd/network/90-cloud-glider.network
systemctl daemon-reload
systemctl disable cloud-glider.service
# Python/cloud-init are removed only from the target root, preserving the
# disposable builder's active SSH/SSM connection throughout provisioning.
# Keep the EC2 kernel; generic kernels and build-only packages consume scarce space.
mapfile -t generic < <(dpkg-query -W -f='${binary:Package}\n' | grep -E '^linux-(image|modules)(-extra)?-[0-9].*-generic$|^linux-image-virtual$' || true)
if [ "${#generic[@]}" -gt 0 ]; then apt-get purge -y "${generic[@]}"; fi
# Preserve the selected target AWS kernel and its modules; headers are build-only.
selected_kernel=$(readlink -f /boot/vmlinuz)
selected_kernel=${selected_kernel##*/vmlinuz-}
test -s "/boot/vmlinuz-$selected_kernel" && test -d "/lib/modules/$selected_kernel"
dpkg-query -W -f='${binary:Package} ${db:Status-Abbrev}\n' |
  awk '$2 == "ii" {print $1}' > /tmp/glider-image/installed-kernels.txt
python3 /tmp/glider-image/prune_kernels.py "$selected_kernel" < /tmp/glider-image/installed-kernels.txt > /tmp/glider-image/obsolete-kernels.txt
mapfile -t obsolete < /tmp/glider-image/obsolete-kernels.txt
if [ "${#obsolete[@]}" -gt 0 ]; then apt-get purge -y "${obsolete[@]}"; fi
test -s "/boot/vmlinuz-$selected_kernel" && test -d "/lib/modules/$selected_kernel"
apt-get purge -y snapd
apt-get purge -y liblzo2-2 squashfs-tools
apt-get clean
