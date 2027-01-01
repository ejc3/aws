#!/bin/bash
# User data of a packing host (dolphin-labs #14508): a machine that runs many CI jobs, each in a VM of its own, and none on
# itself. Rendered by the launcher, which fills in the settings and appends the host's own files; nothing secret is here.
# ARM or x86: it asks the machine what it is. The image brings that processor's fcvm and guest kernel.
set +x
set -euo pipefail
exec >>/var/log/github-app-runner.log 2>&1
# Whatever ends the supervisor, the machine goes: the launcher starts it so that a shutdown deletes it.
trap 'sync; shutdown -h now' EXIT

ROOT=${PACKING_ROOT:-}
LIB=$ROOT/usr/local/lib/packing
DATA=$ROOT/mnt/btrfs/fcvm-scratch
install -d "$LIB"
#@@FILES@@
chmod 0755 "$LIB"/*.sh "$LIB"/packing_host.py

FACTS=$(python3 "$LIB/packing_driver.py")
fact() { jq -r "$1" <<<"$FACTS"; }
echo "packing: $(fact '.provider + " " + .host + " " + .machine') at $(date -Is)"
command -v fcvm >/dev/null || { echo 'packing: this image has no fcvm'; exit 1; }
[ -e /dev/kvm ] || { echo 'packing: no /dev/kvm'; exit 1; }

# Ubuntu upgrades itself soon after a boot: on a machine for some hours that is cores taken from jobs, and apt's lock.
systemctl stop apt-daily.timer apt-daily-upgrade.timer unattended-upgrades.service || true
echo 'DPkg::Lock::Timeout "300";' >/etc/apt/apt.conf.d/90packing-lock-timeout
MISSING=()
for package in nftables btrfs-progs jq $(fact '.packages[]'); do
  dpkg-query -W -f='${Status}\n' "$package" 2>/dev/null | grep -q ' ok installed$' || MISSING+=("$package")
done
if [ ${#MISSING[@]} -gt 0 ]; then
  apt-get update -q
  apt-get install -y -q "${MISSING[@]}"
fi

# The VMs' user: no sudo, no login, nothing of its own but fcvm's store.
id -u packing >/dev/null 2>&1 || useradd -m -s /usr/sbin/nologin packing
getent group kvm >/dev/null || groupadd kvm
chgrp kvm /dev/kvm && chmod 0660 /dev/kvm
[ ! -e /dev/userfaultfd ] || chmod 0666 /dev/userfaultfd

# What a guest may reach is what this host's own unprivileged users may: its network is made by a process of theirs (fcvm's
# rootless stack), perhaps under a subordinate user id, so the rule names who is exempt and not who is held. The internet
# and this host's resolvers, which a clone is given as its own, and nothing else: not the provider's metadata service, this host, or any private address.
EXEMPT=0
for name in systemd-resolve systemd-network systemd-timesync _chrony; do
  uid=$(id -u "$name" 2>/dev/null) && EXEMPT="$EXEMPT, $uid"
done
FORBIDDEN=
for address in $(fact '.forbidden[]'); do
  case $address in *:*) family=ip6 ;; *) family=ip ;; esac
  FORBIDDEN+="    $family daddr $address counter reject"$'\n'
done
RESOLVERS=
for address in $(awk '$1 == "nameserver" {print $2}' /run/systemd/resolve/resolv.conf); do
  case $address in *:*) family=ip6 ;; *) family=ip ;; esac
  RESOLVERS+="    $family daddr $address meta l4proto { tcp, udp } th dport 53 accept"$'\n'
done
[ -n "$RESOLVERS" ] || { echo 'packing: no resolver'; exit 1; }
nft -f - <<NFT
table inet packing
flush table inet packing
table inet packing {
  chain output {
    type filter hook output priority 0; policy accept;
    meta skuid { $EXEMPT } accept
$FORBIDDEN$RESOLVERS    ip daddr 127.0.0.53 meta l4proto { tcp, udp } th dport 53 accept
    fib daddr type local counter reject
    ip daddr { 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16 } counter reject
    ip6 daddr { ::1, fc00::/7, fe80::/10 } counter reject
  }
  chain forward {
    type filter hook forward priority 0; policy drop;
  }
}
NFT

cat >/etc/sysctl.d/99-packing.conf <<'SYSCTL'
kernel.apparmor_restrict_unprivileged_userns = 0
kernel.unprivileged_userns_clone = 1
vm.unprivileged_userfaultfd = 1
net.ipv4.ping_group_range = 0 2147483647
fs.inotify.max_user_instances = 8192
SYSCTL
sysctl -q --system || true

# Every VM's disk is a reflink of the snapshot's, on the local disks: on a network disk 80 VMs stalled (#14508).
mapfile -t DISKS < <(fact '.disks[]')
[ ${#DISKS[@]} -gt 0 ] || { echo 'packing: no local disk'; exit 1; }
PROFILE=(-d single -m single)
[ ${#DISKS[@]} -eq 1 ] || PROFILE=(-d raid0 -m raid0)
mkfs.btrfs -q "${PROFILE[@]}" "${DISKS[@]}"
mkdir -p "$ROOT/mnt/btrfs"
mount -o noatime "${DISKS[0]}" "$ROOT/mnt/btrfs"
# The image's config names both directories (runner-app/images/dolphin-labs-fcvm-runner.sh): fcvm's kernel, firecracker and
# first disk come from the image, not from the internet.
install -d -o packing -g packing "$DATA" "$ROOT/mnt/btrfs/fcvm-assets"
cp -a "$ROOT/opt/fcvm/assets/." "$ROOT/mnt/btrfs/fcvm-assets/"
chown -R packing:packing "$ROOT/mnt/btrfs/fcvm-assets"

export FCVM_DATA_DIR=$DATA
fcvm setup --runtime-dir --config /etc/fcvm/rootfs-config.toml
runuser -u packing -- env HOME=/home/packing FCVM_DATA_DIR="$DATA" fcvm setup --config /etc/fcvm/rootfs-config.toml

ADDRESSES=$(ip -j addr show scope global | jq -c '[.[].addr_info[].local]')
PACKING_CONFIG=$(jq -cn --argjson facts "$FACTS" --argjson addresses "$ADDRESSES" --argjson set '@@CONFIG@@' \
  '$set + ($facts | {provider, host, key, forbidden}) + {addresses: $addresses}')
export PACKING_CONFIG
python3 "$LIB/packing_host.py"
echo "packing: done at $(date -Is); powering off"
