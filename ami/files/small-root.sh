#!/bin/bash
# Only the one blank 2 GiB non-root EBS disk is eligible for formatting.
set -euo pipefail
root=/mnt/cloud-glider-root
mapfile -t disks < <(lsblk -dnpo NAME,TYPE,SIZE -b | awk '$2 == "disk" && $3 == 2147483648 {print $1}')
test "${#disks[@]}" -eq 1 || { echo 'Expected exactly one 2 GiB target disk' >&2; exit 1; }
disk=${disks[0]}
test "$(lsblk -nrpo NAME "$disk" | wc -l)" -eq 1
! lsblk -nrpo MOUNTPOINT "$disk" | grep -q '[^[:space:]]'
test -z "$(wipefs --noheadings --output TYPE "$disk")"
sgdisk --clear --new=1:2048:+128M --typecode=1:ef00 --new=2:0:0 --typecode=2:8300 "$disk"
partprobe "$disk"
udevadm settle
mapfile -t partitions < <(lsblk -nrpo NAME,TYPE "$disk" | awk '$2 == "part" {print $1}')
test "${#partitions[@]}" -eq 2
efi=${partitions[0]}
fs=${partitions[1]}
mkfs.vfat -F 32 "$efi"
mkfs.ext4 -m 1 "$fs"
mkdir -p "$root"
mount "$fs" "$root"
cleanup() { umount -R "$root"; }
trap cleanup EXIT
rsync -aHAXx --numeric-ids / "$root/" \
  --exclude=/dev/* --exclude=/proc/* --exclude=/sys/* --exclude=/run/* \
  --exclude=/tmp/* --exclude=/mnt/* --exclude=/media/* --exclude=/lost+found \
  --exclude=/boot/efi/* --exclude=/home/* --exclude=/root/* \
  --exclude=/var/lib/cloud/* --exclude=/var/lib/amazon/* --exclude=/var/lib/snapd/* \
  --exclude=/var/log/* --exclude=/var/cache/apt/*
# /boot may be a separate filesystem on the source AMI, so the root rsync
# above deliberately does not traverse it. Copy it explicitly, excluding the
# source ESP and GRUB configuration; both are rebuilt for the target disk.
rsync -aHAXx --numeric-ids /boot/ "$root/boot/" --exclude=/efi/*** --exclude=/grub/***
shopt -s nullglob
kernels=("$root"/boot/vmlinuz-*)
shopt -u nullglob
test "${#kernels[@]}" -gt 0 || { echo 'Target /boot contains no kernel' >&2; exit 1; }
for kernel in "${kernels[@]}"; do
  version=${kernel##*/vmlinuz-}
  test -s "$kernel" && test -d "$root/lib/modules/$version" || {
    echo "Missing target kernel or modules for $version" >&2; exit 1;
  }
done
mkdir -p "$root/boot/efi"
mount "$efi" "$root/boot/efi"
printf 'UUID=%s / ext4 defaults 0 1\nUUID=%s /boot/efi vfat umask=0077 0 1\n' \
  "$(blkid -s UUID -o value "$fs")" "$(blkid -s UUID -o value "$efi")" > "$root/etc/fstab"
for path in dev proc sys run; do
  mount --rbind "/$path" "$root/$path"
  mount --make-rslave "$root/$path"
done
# Initramfs scratch space belongs on the disposable builder's larger root disk.
# The generated boot artifact remains on the target, but temporary unpacked
# modules must not consume the final 2 GiB filesystem.
mkdir -p /var/tmp/cloud-glider-initramfs "$root/var/tmp"
mount --bind /var/tmp/cloud-glider-initramfs "$root/var/tmp"
# Override the source image's 40-force-partuuid.cfg: the target has a new UUID.
# Use normal initramfs boot and avoid importing host boot entries.
printf 'GRUB_FORCE_PARTUUID=\nGRUB_DISABLE_LINUX_UUID=false\nGRUB_DISABLE_OS_PROBER=true\nGRUB_CMDLINE_LINUX="console=tty0 console=ttyAMA0,115200n8"\n' > "$root/etc/default/grub.d/99-cloud-glider.cfg"
chroot "$root" update-initramfs -u -k all
chroot "$root" grub-install --target=arm64-efi --efi-directory=/boot/efi --bootloader-id=ubuntu --removable --no-nvram
chroot "$root" update-grub
# The removable ARM64 loader may start with its prefix on the ESP. Give
# that lookup path a UUID-based bridge to the root filesystem's real config.
mkdir -p "$root/boot/efi/boot/grub"
printf 'search --no-floppy --fs-uuid --set=root %s\nset prefix=($root)/boot/grub\nconfigfile $prefix/grub.cfg\n' \
  "$(blkid -s UUID -o value "$fs")" > "$root/boot/efi/boot/grub/grub.cfg"
chroot "$root" grub-script-check /boot/efi/boot/grub/grub.cfg
# Successful tool exit codes alone do not prove a bootable image was assembled.
test -s "$root/boot/efi/EFI/BOOT/BOOTAA64.EFI"
chroot "$root" grub-script-check /boot/grub/grub.cfg
for kernel in "${kernels[@]}"; do
  version=${kernel##*/vmlinuz-}
  test -s "$root/boot/initrd.img-$version" || {
    echo "Missing target initramfs for $version" >&2; exit 1;
  }
  chroot "$root" lsinitramfs "/boot/initrd.img-$version" >/dev/null
  grep -F "vmlinuz-$version" "$root/boot/grub/grub.cfg" | grep '^[[:space:]]*linux' >/dev/null || {
    echo "GRUB has no kernel entry for $version" >&2; exit 1;
  }
  grep -F "initrd.img-$version" "$root/boot/grub/grub.cfg" | grep '^[[:space:]]*initrd' >/dev/null || {
    echo "GRUB has no initramfs entry for $version" >&2; exit 1;
  }
done
grep -Fq "root=UUID=$(blkid -s UUID -o value "$fs")" "$root/boot/grub/grub.cfg" || {
  echo 'GRUB does not reference the target root UUID' >&2; exit 1;
}
# Builder access is not enabled on generation instances. A smoke-test stack can
# explicitly enable SSM with its own test-only role.
systemctl --root="$root" disable amazon-ssm-agent.service ssh.service ssh.socket
# Keep concrete boot/network packages before removing Python-dependent tooling.
for package in systemd systemd-sysv systemd-resolved systemd-timesyncd iproute2 ca-certificates bash coreutils; do
  if chroot "$root" dpkg-query -W -f='${db:Status-Status}' "$package" 2>/dev/null | grep -qx installed; then
    chroot "$root" apt-mark manual "$package"
  fi
done
for kernel in "${kernels[@]}"; do
  version=${kernel##*/vmlinuz-}
  for package in "linux-image-$version" "linux-modules-$version"; do
    if chroot "$root" dpkg-query -W -f='${db:Status-Status}' "$package" 2>/dev/null | grep -qx installed; then
      chroot "$root" apt-mark manual "$package"
    fi
  done
done
printf '#!/bin/sh\nexit 101\n' > "$root/usr/sbin/policy-rc.d"
chmod 0755 "$root/usr/sbin/policy-rc.d"
# Ubuntu's GRUB package tools depend on Python. The already-installed removable
# EFI loader and generated configuration are the boot artifacts, so retain them
# across package removal and verify them again below.
mkdir -p /var/tmp/cloud-glider-boot-backup
rsync -aHAX "$root/boot/" /var/tmp/cloud-glider-boot-backup/
mapfile -t boot_packages < <(chroot "$root" dpkg-query -W -f='${binary:Package} ${db:Status-Abbrev}\n' |
  awk '$2 == "ii" && ($1 == "shim-signed" || $1 == "grub-efi-arm64-signed" || $1 == "grub2-common" || $1 == "grub-common") {print $1}')
if [ "${#boot_packages[@]}" -gt 0 ]; then
  chroot "$root" env DEBIAN_FRONTEND=noninteractive SYSTEMD_OFFLINE=1 apt-get remove -y --allow-remove-essential "${boot_packages[@]}"
fi
mapfile -t python_packages < <(chroot "$root" dpkg-query -W -f='${binary:Package} ${db:Status-Abbrev}\n' |
  awk '$2 == "ii" && ($1 ~ /^python/ || $1 ~ /^libpython/) {print $1}')
chroot "$root" env DEBIAN_FRONTEND=noninteractive SYSTEMD_OFFLINE=1 apt-get purge -y cloud-init netplan.io "${python_packages[@]}"
chroot "$root" env DEBIAN_FRONTEND=noninteractive SYSTEMD_OFFLINE=1 apt-get autoremove --purge -y
rsync -aHAX /var/tmp/cloud-glider-boot-backup/ "$root/boot/"
test -s "$root/boot/efi/EFI/BOOT/BOOTAA64.EFI"
test -s "$root/boot/grub/grub.cfg"
rm -rf "$root/var/lib/apt/lists/"*
rm -f "$root/usr/sbin/policy-rc.d"
# Remove only residual interpreter/cache paths after dpkg has purged their owners.
rm -rf "$root/usr/lib/python3" "$root/usr/lib/python3.12" "$root/usr/local/lib/python3.12"
rm -f "$root/usr/bin/python" "$root/usr/bin/python3" "$root/usr/bin/python3.12"
ln -sfn /run/systemd/resolve/stub-resolv.conf "$root/etc/resolv.conf"
systemctl --root="$root" enable systemd-networkd.service systemd-networkd-wait-online.service systemd-resolved.service cloud-glider-bootstrap.service
systemctl --root="$root" disable apt-daily.timer apt-daily-upgrade.timer
chroot "$root" dpkg-query -W > "$root/etc/cloud-glider/packages.txt"
chroot "$root" /opt/cloud-glider/bin/cloud-glider-boot --write-image-manifest --expected-sha256 "$DAEMON_SHA256" --source-commit "$SOURCE_COMMIT"
chroot "$root" /opt/cloud-glider/bin/cloud-glider-boot --verify --expected-sha256 "$DAEMON_SHA256"
for kernel in "${kernels[@]}"; do
  version=${kernel##*/vmlinuz-}
  test -s "$kernel" && test -d "$root/lib/modules/$version"
done

# Native systemd-networkd configuration replaces cloud-init/netplan.
rm -f "$root/etc/netplan/50-cloud-init.yaml"
install -d -m 0750 -o "$(id -u ubuntu)" -g "$(id -g ubuntu)" "$root/home/ubuntu"
# New instances must receive fresh identities; no baked launch config or keys.
rm -f "$root/etc/cloud-glider/bootstrap.json" "$root/etc/ssh/ssh_host_"* "$root/var/lib/systemd/random-seed"
truncate -s 0 "$root/etc/machine-id"
rm -f "$root/var/lib/dbus/machine-id"
ln -s /etc/machine-id "$root/var/lib/dbus/machine-id"
# Do not preserve any Packer SSH key in cloud-init's default account.
rm -f "$root/etc/sudoers.d/90-cloud-init-users"
test ! -e "$root/etc/systemd/system/multi-user.target.wants/cloud-glider.service"
# Leave at least 384 MiB for logs, temporary data, and maintenance.
available=$(df --output=avail -B1 "$root" | tail -1)

df -h "$root"
du -xhd1 "$root/usr" "$root/var" "$root/opt" | sort -h
du -xhd1 "$root/usr/local" "$root/usr/lib" | sort -h
chroot "$root" dpkg-query -W \
  -f='${Installed-Size}\t${binary:Package}\n' |
  sort -nr | sed -n '1,30p'
printf 'Available bytes: %s; required: 402653184\n' "$available"

test "$available" -ge 402653184 || {
  echo 'Insufficient 2 GiB root headroom' >&2
  exit 1
}
sync
