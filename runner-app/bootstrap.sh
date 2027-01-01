#!/bin/bash
# github-app-runner bootstrap. User data for one ephemeral x86 runner, rendered per launch by
# runner-app/app_runner.py (it fills in the repo, labels and registration mode; nothing secret is in here).
#
# Canonical's Ubuntu 24.04: no NVMe, no fcvm. The repos' workflows install their own Node/Python
# (setup-node, setup-python) and browsers (`playwright install --with-deps`, which uses apt
# through sudo), so this installs only the runner and passwordless sudo for it.
#
# A repo that opts in (`image` in runner-app.tf) boots a prebuilt image instead
# (runner-app-image.tf), whose builder ran this same file's install steps (PREPARE_ONLY, below).
# Each install step skips what is already there, so such a host goes straight to registration;
# whatever is missing, or older than this file's pins, is installed as on Canonical's image.
set +x
set -euo pipefail
exec >>/var/log/github-app-runner.log 2>&1

# The image builder (runner-app/image-build.sh) runs this file with
# GITHUB_APP_RUNNER_PREPARE_ONLY=1: install, then stop before anything that registers a runner.
# User data never sets it, so a job host always registers, runs its job and powers off.
PREPARE_ONLY=${GITHUB_APP_RUNNER_PREPARE_ONLY:-0}

# Whatever happens -- the job finished, registration failed, any step below broke -- the host
# powers off, and InstanceInitiatedShutdownBehavior=terminate deletes it. Nothing is reused.
if [ "$PREPARE_ONLY" != 1 ]; then
  trap 'sync; shutdown -h now' EXIT
fi

REPO='@@REPO@@'
LABELS='@@LABELS@@'
REGISTRATION='@@REGISTRATION@@'
RUNNER_VERSION='2.338.2'
case "$(uname -m)" in
  aarch64|arm64)
    RUNNER_ARCH='arm64'
    RUNNER_SHA256='670adb2f268fe21dcbb58b3db0e0aa9d5b3bddfe2c651481336e561ff86de945'
    ;;
  x86_64|amd64)
    RUNNER_ARCH='x64'
    RUNNER_SHA256='baebf204307bac6193480852732f0aba2ae97b6c5597c244f4d5558390147c40'
    ;;
  *)
    echo "github-app-runner: unsupported architecture $(uname -m)" >&2
    exit 1
    ;;
esac
# The control region (app_runner.py CONTROL_REGION), whatever region this host runs in: the bootstrap credential is
# always written there. Its read below names the region as well, so nothing on the host can move it.
CONTROL_REGION=us-west-1
export AWS_DEFAULT_REGION=$CONTROL_REGION DEBIAN_FRONTEND=noninteractive

IMDS=http://169.254.169.254/latest
IMDS_TOKEN=$(curl -fsS -X PUT "$IMDS/api/token" -H 'X-aws-ec2-metadata-token-ttl-seconds: 300')
INSTANCE_ID=$(curl -fsS -H "X-aws-ec2-metadata-token: $IMDS_TOKEN" "$IMDS/meta-data/instance-id")
echo "github-app-runner: $INSTANCE_ID for $REPO [$LABELS] at $(date -Is)"
if [ -f /etc/github-app-runner/image ]; then
  echo "github-app-runner: prebuilt image $(cat /etc/github-app-runner/image)"
fi

# Wait for the dpkg lock instead of failing: a fresh Ubuntu often runs apt-daily or
# unattended-upgrades while user data starts. System-wide, so it also covers apt calls made
# by the runner's own installdependencies.sh.
echo 'DPkg::Lock::Timeout "300";' > /etc/apt/apt.conf.d/90github-app-runner-lock-timeout
PACKAGES=(python3-boto3 git curl jq unzip zip build-essential ca-certificates)
MISSING=()
for package in "${PACKAGES[@]}"; do
  dpkg-query -W -f='${Status}\n' "$package" 2>/dev/null | grep -q ' ok installed$' || MISSING+=("$package")
done
if [ ${#MISSING[@]} -gt 0 ]; then
  apt-get update -q
  apt-get install -y -q "${PACKAGES[@]}"
fi

id -u runner >/dev/null 2>&1 || useradd -m -s /bin/bash runner
echo 'runner ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/runner
chmod 440 /etc/sudoers.d/runner

# A prebuilt image already has this runner, unpacked by this block, which names its version in
# .runner-version last. Any other version, or none, is downloaded and verified afresh.
DIR=/home/runner/actions-runner
if [ "$(cat "$DIR/.runner-version" 2>/dev/null || true)" != "$RUNNER_VERSION" ]; then
  rm -rf "$DIR"
  mkdir -p "$DIR"
  curl -fsSL -o /tmp/actions-runner.tgz \
    "https://github.com/actions/runner/releases/download/v$RUNNER_VERSION/actions-runner-linux-${RUNNER_ARCH:-x64}-$RUNNER_VERSION.tar.gz"
  echo "$RUNNER_SHA256  /tmp/actions-runner.tgz" | sha256sum -c -
  tar xzf /tmp/actions-runner.tgz -C "$DIR"
  rm -f /tmp/actions-runner.tgz
  "$DIR/bin/installdependencies.sh"
  echo "$RUNNER_VERSION" > "$DIR/.runner-version"
  chown -R runner:runner "$DIR"
fi

# The tool cache lives where GitHub's hosted images keep it. setup-python's prebuilt
# interpreters are built with that prefix: from the runner's default _work/_tool, python runs
# only with the LD_LIBRARY_PATH setup-python exports, so any subprocess started with a clean
# environment dies with "libpython3.11.so.1.0: cannot open shared object file".
TOOL_CACHE=/opt/hostedtoolcache
install -d -o runner -g runner "$TOOL_CACHE"

# Jobs run in /home/runner/work/<repo>/<repo>, the hosted runners' layout. actions/cache stores
# a path outside the workspace (~/.cache/ms-playwright, ~/.npm) relative to the workspace, so a
# cache saved on a hosted runner restored into actions-runner/.cache instead: a
# "cache hit" that left Playwright's browsers where nothing looks for them.
WORK=/home/runner/work
install -d -o runner -g runner "$WORK"

if [ "$PREPARE_ONLY" = 1 ]; then
  echo "github-app-runner: installed for an image build at $(date -Is); not registering"
  exit 0
fi

# Unprivileged user namespaces on every host, as the KVM hosts below already have them: Ubuntu 24.04's
# AppArmor default (kernel.apparmor_restrict_unprivileged_userns=1) refuses them. dolphin-labs' Buck2 checks
# bind-mount a shared tree (web's node_modules) read-only into each check's work tree inside one
# (build/rules/defs.bzl); without it every Jest check copies 1.3 GB, about 25 times the time
# (dolphin-labs#7230). A kernel setting, so it is set on each boot here, not baked into an image.
sysctl -w kernel.apparmor_restrict_unprivileged_userns=0 || true
sysctl -w kernel.unprivileged_userns_clone=1 || true

# Bare-metal KVM setup for dolphin-labs-hq/dolphin-labs fcvm snapshots and cgroup v2 bin-packing
# (ejc3/aws#1380). Runs only on hosts launched with the `kvm` label, before reading any bootstrap
# credential or registering with GitHub: a host without /dev/kvm, local NVMe Btrfs scratch, tmpfs,
# or delegated cgroup v2 controllers refuses to register and powers off.
KVM_HOST=0
NESTED_HOST=0
case ",$LABELS," in
  *,kvm,*) KVM_HOST=1 ;;
  *,nested,*) KVM_HOST=1 NESTED_HOST=1 ;;
esac

# A nested host runs a pull request's code in VMs whose rootless network traffic is made by host processes of the
# runner user, which a hop limit of 1 does not stop (dolphin-labs #13147). Refuse that user the instance metadata
# service, and anything forwarded to it, before the runner registers; if the rule cannot be set, do not register.
if [ "$NESTED_HOST" = 1 ]; then
  command -v nft >/dev/null 2>&1 || { apt-get update -q && apt-get install -y -q nftables; }
  nft -f - <<'NFT_EOF'
table inet github_runner_metadata
flush table inet github_runner_metadata
table inet github_runner_metadata {
  chain output {
    type filter hook output priority 0; policy accept;
    meta skuid != 0 ip daddr 169.254.169.254 reject
    meta skuid != 0 ip6 daddr fd00:ec2::254 reject
  }
  chain forward {
    type filter hook forward priority 0; policy accept;
    ip daddr 169.254.169.254 reject
    ip6 daddr fd00:ec2::254 reject
  }
}
NFT_EOF
fi

if [ "$KVM_HOST" = 1 ]; then
  KVM_DEVICE=${FCVM_KVM_DEVICE:-/dev/kvm}
  USERFAULTFD_DEVICE=${FCVM_USERFAULTFD_DEVICE:-/dev/userfaultfd}
  UDEV_RULES_DIR=${FCVM_UDEV_RULES_DIR:-/etc/udev/rules.d}
  SYSCTL_D_DIR=${FCVM_SYSCTL_D_DIR:-/etc/sysctl.d}
  PROC_SYS_ROOT=${FCVM_PROC_SYS:-/proc/sys}
  CGROUP_ROOT=${FCVM_CGROUP_ROOT:-/sys/fs/cgroup}
  CGROUP_SLICE_NAME=${FCVM_CGROUP_SLICE_NAME:-dolphin-ci.slice}
  CGROUP_SLICE_DIR="$CGROUP_ROOT/$CGROUP_SLICE_NAME"
  SYSTEMD_UNIT_DIR=${FCVM_SYSTEMD_UNIT_DIR:-/etc/systemd/system}
  BTRFS_MOUNT=${FCVM_BTRFS_MOUNT:-/mnt/btrfs}
  SCRATCH_DIR=${FCVM_SCRATCH_DIR:-$BTRFS_MOUNT/fcvm-scratch}
  ASSETS_DIR=${FCVM_ASSETS_DIR:-$(dirname "$SCRATCH_DIR")/fcvm-assets}
  TMPFS_DIR=${FCVM_TMPFS_DIR:-/mnt/fcvm-tmpfs}
  TMPFS_SIZE=${FCVM_TMPFS_SIZE:-32G}
  MIN_SCRATCH_KIB=${FCVM_MIN_SCRATCH_KIB:-20971520} # 20 GiB
  FCVM_BIN_PATH=${FCVM_BIN:-/usr/local/bin/fcvm}
  FCVM_KERNEL_FILE=${FCVM_KERNEL_PATH:-/opt/fcvm/vmlinux}
  FCVM_OPT_DIR=$(dirname "$FCVM_KERNEL_FILE")
  FCVM_CONFIG_FILE=${FCVM_CONFIG_PATH:-/etc/fcvm/rootfs-config.toml}
  FCVM_PREBAKED_ASSETS_DIR=${FCVM_PREBAKED_ASSETS_DIR:-$FCVM_OPT_DIR/assets}

  # 1. Hardware KVM device R/W access for the runner user via the kvm group, plus Ubuntu 24.04
  #    userns/UFFD sysctls and /dev/userfaultfd permissions (ejc3/aws#1391).
  if [ ! -e "$KVM_DEVICE" ] || [ -d "$KVM_DEVICE" ]; then
    echo "github-app-runner: FATAL: $KVM_DEVICE missing on KVM runner; refusing to register" >&2
    exit 1
  fi
  getent group kvm >/dev/null 2>&1 || groupadd -f kvm
  usermod -aG kvm runner
  chgrp kvm "$KVM_DEVICE"
  chmod 0660 "$KVM_DEVICE"
  mkdir -p "$UDEV_RULES_DIR" "$SYSCTL_D_DIR"
  printf 'KERNEL=="kvm", GROUP="kvm", MODE="0660"\n' > "$UDEV_RULES_DIR/99-dolphin-kvm.rules"
  printf 'KERNEL=="userfaultfd", MODE="0666"\n' > "$UDEV_RULES_DIR/99-fcvm-userfaultfd.rules"
  cat > "$SYSCTL_D_DIR/99-fcvm.conf" <<'SYSCTL_EOF'
# Ubuntu 24.04 userns, UFFD snapshot paging, and guest networking sysctls for ejc3/fcvm (ejc3/aws#1391).
kernel.apparmor_restrict_unprivileged_userns = 0
kernel.unprivileged_userns_clone = 1
vm.unprivileged_userfaultfd = 1
net.ipv4.conf.all.forwarding = 1
net.ipv4.ping_group_range = 0 2147483647
SYSCTL_EOF
  chmod 0644 "$SYSCTL_D_DIR/99-fcvm.conf"
  for sysctl_pair in \
    'kernel.apparmor_restrict_unprivileged_userns=0' \
    'kernel.unprivileged_userns_clone=1' \
    'vm.unprivileged_userfaultfd=1' \
    'net.ipv4.conf.all.forwarding=1' \
    'net.ipv4.ping_group_range=0 2147483647'; do
    sysctl_key=${sysctl_pair%%=*}
    if [ -r "$PROC_SYS_ROOT/${sysctl_key//./\/}" ]; then
      sysctl -w "$sysctl_pair" >/dev/null 2>&1 || true
    fi
  done
  if [ -e "$USERFAULTFD_DEVICE" ] && [ ! -d "$USERFAULTFD_DEVICE" ]; then
    chmod 0666 "$USERFAULTFD_DEVICE" || true
  fi

  # 2. Local NVMe instance store formatted as Btrfs at /mnt/btrfs for CoW reflink snapshots and
  #    per-action FCVM_DATA_DIR isolation (>= 20 GiB free).
  ROOT_SRC=$(findmnt -no SOURCE /)
  ROOT_DEV=$(lsblk -dn -o PKNAME "$ROOT_SRC")
  if [ -z "$ROOT_DEV" ]; then
    echo "github-app-runner: FATAL: cannot identify root disk; refusing to format" >&2
    exit 1
  fi
  NVME_DEVS=$(lsblk -dn -o NAME,TYPE,MODEL | awk -v root="$ROOT_DEV" \
    '$1 != root && $2 == "disk" && / Amazon EC2 NVMe Instance Storage[[:space:]]*$/ {print "/dev/" $1}')
  if [ -z "$NVME_DEVS" ]; then
    echo "github-app-runner: FATAL: no instance-store NVMe found for $BTRFS_MOUNT; refusing to register" >&2
    exit 1
  fi
  command -v mkfs.btrfs >/dev/null 2>&1 || { apt-get update -q && apt-get install -y -q btrfs-progs; }
  mkdir -p "$BTRFS_MOUNT"
  if mountpoint -q "$BTRFS_MOUNT"; then
    # Accept an existing Btrfs mount only when every member is one of this host's instance stores.
    MOUNTED_DEVS=$(btrfs filesystem show --raw "$BTRFS_MOUNT" | awk '$1 == "devid" {print $NF}' | sort)
    if [ "$MOUNTED_DEVS" != "$(sort <<< "$NVME_DEVS")" ]; then
      echo "github-app-runner: FATAL: unexpected devices mounted at $BTRFS_MOUNT" >&2
      exit 1
    fi
    mount -o remount,user_subvol_rm_allowed "$BTRFS_MOUNT"
  else
    mapfile -t NVME_PATHS <<< "$NVME_DEVS"
    # The first boot of an ephemeral runner gets blank disks. Refuse existing filesystem signatures.
    if [ "${#NVME_PATHS[@]}" -ge 2 ]; then
      mkfs.btrfs -d raid0 -m raid0 "${NVME_PATHS[@]}"
    else
      mkfs.btrfs "${NVME_PATHS[0]}"
    fi
    mount -o user_subvol_rm_allowed "${NVME_PATHS[0]}" "$BTRFS_MOUNT"
  fi
  install -d -o runner -g runner -m 0755 "$SCRATCH_DIR"
  install -d -o runner -g runner -m 0755 "$ASSETS_DIR"
  AVAIL_KIB=$(df -Pk "$SCRATCH_DIR" | awk 'NR == 2 { print $4 }')
  if [ -z "$AVAIL_KIB" ] || [ "$AVAIL_KIB" -lt "$MIN_SCRATCH_KIB" ]; then
    echo "github-app-runner: FATAL: $SCRATCH_DIR has ${AVAIL_KIB:-0} KiB free (< $MIN_SCRATCH_KIB KiB required)" >&2
    exit 1
  fi

  # 3. Sized tmpfs mount for ephemeral Layer 2 runtime checkpoints (--memory-dir).
  mkdir -p "$TMPFS_DIR"
  if [ "$(findmnt -no FSTYPE "$TMPFS_DIR" 2>/dev/null || true)" != tmpfs ]; then
    RUNNER_UID=$(id -u runner)
    RUNNER_GID=$(id -g runner)
    mount -t tmpfs -o "size=$TMPFS_SIZE,mode=0755,uid=$RUNNER_UID,gid=$RUNNER_GID" tmpfs "$TMPFS_DIR"
  fi

  # 4. Unified cgroup v2 delegation (dolphin-ci.slice with cpu, memory, io controllers writable by runner).
  if [ ! -f "$CGROUP_ROOT/cgroup.controllers" ] || [ ! -f "$CGROUP_ROOT/cgroup.subtree_control" ]; then
    echo "github-app-runner: FATAL: unified cgroup v2 hierarchy not mounted at $CGROUP_ROOT; refusing to register" >&2
    exit 1
  fi
  mkdir -p "$SYSTEMD_UNIT_DIR"
  cat > "$SYSTEMD_UNIT_DIR/$CGROUP_SLICE_NAME" <<'SLICE_EOF'
[Unit]
Description=Delegated cgroup v2 slice for Dolphin CI fcvm bin-packing
Before=slices.target

[Slice]
CPUAccounting=yes
MemoryAccounting=yes
IOAccounting=yes
TasksAccounting=yes
SLICE_EOF
  if command -v systemctl >/dev/null 2>&1; then
    systemctl daemon-reload >/dev/null 2>&1 || true
    systemctl start "$CGROUP_SLICE_NAME" >/dev/null 2>&1 || true
  fi
  if ! (grep -qw cpu "$CGROUP_ROOT/cgroup.subtree_control" && grep -qw memory "$CGROUP_ROOT/cgroup.subtree_control" && grep -qw io "$CGROUP_ROOT/cgroup.subtree_control"); then
    printf '+cpu +memory +io\n' > "$CGROUP_ROOT/cgroup.subtree_control"
  fi
  mkdir -p "$CGROUP_SLICE_DIR"
  if [ ! -f "$CGROUP_SLICE_DIR/cgroup.subtree_control" ]; then
    echo "github-app-runner: FATAL: $CGROUP_SLICE_DIR/cgroup.subtree_control missing; refusing to register" >&2
    exit 1
  fi
  if ! (grep -qw cpu "$CGROUP_SLICE_DIR/cgroup.subtree_control" && grep -qw memory "$CGROUP_SLICE_DIR/cgroup.subtree_control" && grep -qw io "$CGROUP_SLICE_DIR/cgroup.subtree_control"); then
    printf '+cpu +memory +io\n' > "$CGROUP_SLICE_DIR/cgroup.subtree_control"
  fi
  for ctrl in cpu memory io; do
    if ! grep -qw "$ctrl" "$CGROUP_SLICE_DIR/cgroup.subtree_control"; then
      echo "github-app-runner: FATAL: cgroup v2 controller $ctrl not delegated in $CGROUP_SLICE_DIR" >&2
      exit 1
    fi
  done
  chown runner:runner "$CGROUP_SLICE_DIR"
  chmod 0755 "$CGROUP_SLICE_DIR"
  for cg_file in cgroup.procs cgroup.subtree_control cgroup.threads; do
    [ -e "$CGROUP_SLICE_DIR/$cg_file" ] && chown runner:runner "$CGROUP_SLICE_DIR/$cg_file"
  done

  # 5. Standard paths for pinned fcvm binary and Firecracker guest kernel (verified fail-closed by
  #    dolphin-labs `build/fcvm_snapshot_builder.py check-host` against `build/fcvm/layers.json`).
  #    When booted from the pre-baked dolphin-labs-fcvm-runner AMI (ejc3/aws#1391), hydrate
  #    pre-staged non-KVM assets onto the fresh NVMe Btrfs volume, create /run/fcvm-<uid>, and
  #    complete `fcvm setup` on canonical FCVM_DATA_DIR before registering so `fcvm_setup_host.sh`
  #    takes its <1s fast-path.
  install -d -o runner -g runner -m 0755 "$FCVM_OPT_DIR"
  if [ -x "$FCVM_BIN_PATH" ] && [ -f "$FCVM_CONFIG_FILE" ]; then
    if [ -d "$FCVM_PREBAKED_ASSETS_DIR" ]; then
      cp -a "$FCVM_PREBAKED_ASSETS_DIR/." "$ASSETS_DIR/"
      chown -R runner:runner "$ASSETS_DIR"
    fi
    env FCVM_DATA_DIR="$SCRATCH_DIR" "$FCVM_BIN_PATH" setup --runtime-dir --config "$FCVM_CONFIG_FILE" \
      || echo "github-app-runner: WARNING: fcvm setup --runtime-dir failed; job bootstrap will retry" >&2
    if sudo -u runner -H env FCVM_DATA_DIR="$SCRATCH_DIR" "$FCVM_BIN_PATH" setup --config "$FCVM_CONFIG_FILE"; then
      if [ -f "$FCVM_OPT_DIR/.fcvm-install-stamp" ]; then
        STAMP_COMMIT=$(awk '{print $1; exit}' "$FCVM_OPT_DIR/.fcvm-install-stamp")
        if [ -n "$STAMP_COMMIT" ]; then
          printf '%s\n' "$STAMP_COMMIT" > "$ASSETS_DIR/.fcvm-setup-commit"
          chown runner:runner "$ASSETS_DIR/.fcvm-setup-commit"
        fi
      fi
    else
      echo "github-app-runner: WARNING: pre-registration fcvm setup failed; job bootstrap will retry" >&2
    fi
  fi
  echo "github-app-runner: KVM host ready (kvm=$KVM_DEVICE scratch=$SCRATCH_DIR assets=$ASSETS_DIR tmpfs=$TMPFS_DIR cgroup=$CGROUP_SLICE_DIR fcvm=$FCVM_BIN_PATH kernel=$FCVM_KERNEL_FILE)"
fi

# The jobs of a nested host have no AWS credentials (the rule above), so root leaves them addresses of the warm VM
# snapshots in the CI store (vm_snapshot_urls.py, embedded here). Without them a job does its work without a snapshot,
# so nothing that goes wrong here, and no slow store, keeps the host from registering.
if [ "$NESTED_HOST" = 1 ]; then
  SNAPSHOT_URLS_DIR=${FCVM_SNAPSHOT_URLS_DIR:-/run/fcvm-snapshot-urls}
  timeout -k 2 20 python3 - '@@CI_STORE@@' "${FCVM_SNAPSHOT_READER:-runner}" "$SNAPSHOT_URLS_DIR" <<'SNAPSHOT_URLS_PY' \
    || echo "github-app-runner: no VM snapshots: reading the CI store failed or took over 20 s"
@@VM_SNAPSHOT_URLS@@
SNAPSHOT_URLS_PY
fi

case "$REGISTRATION" in
  jit|repository) ;;
  *) echo "github-app-runner: invalid registration mode" >&2; exit 1 ;;
esac

# The controller writes the repo registration token or the organization's runner-specific
# JIT configuration only after EC2 accepted the launch. The parameter is readable by this
# instance alone, and must be deleted successfully before a job can start.
BOOTSTRAP_CREDENTIAL=$(python3 - "$INSTANCE_ID" "$CONTROL_REGION" <<'PY'
import sys
import time

import boto3
import botocore.exceptions

ssm = boto3.client('ssm', region_name=sys.argv[2])
name = f'/github-runner/bootstrap/{sys.argv[1]}'
for _ in range(60):
    try:
        value = ssm.get_parameter(Name=name, WithDecryption=True)['Parameter']['Value']
        break
    except ssm.exceptions.ParameterNotFound:
        time.sleep(2)
    except botocore.exceptions.ClientError as error:
        # The role may read only a parameter tagged with this instance's ARN. Before the
        # controller has written it there is no tag to match, so IAM answers AccessDenied, not
        # ParameterNotFound: that is "not yet", within the same bounded wait.
        if error.response.get('Error', {}).get('Code') not in ('AccessDeniedException', 'AccessDenied'):
            raise
        time.sleep(2)
else:
    sys.exit('no bootstrap credential arrived')
ssm.delete_parameter(Name=name)
print(value)
PY
)

cd "$DIR"
if [ "$REGISTRATION" = repository ]; then
  # Pass the token through stdin to config.sh's environment. Command arguments are readable
  # in /proc/<pid>/cmdline, and the token is live until registration completes.
  printf '%s' "$BOOTSTRAP_CREDENTIAL" | sudo -u runner -H bash -c \
    'ACTIONS_RUNNER_INPUT_TOKEN=$(cat) exec ./config.sh --unattended --url "https://github.com/$1" --name "$2" --labels "$3" --ephemeral --disableupdate --work "$4"' \
    _ "$REPO" "$INSTANCE_ID" "$LABELS" "$WORK"
  unset BOOTSTRAP_CREDENTIAL
else
  # JIT skips config.sh, which normally initializes .env and captures the runner's PATH.
  sudo -u runner -H bash ./env.sh
fi

# .env is read by the runner's listener, and its variables reach every job:
# AGENT_TOOLSDIRECTORY for the setup-* actions, RUNNER_TOOL_CACHE for the runner's own
# ${{ runner.tool_cache }}.
printf 'AGENT_TOOLSDIRECTORY=%s\nRUNNER_TOOL_CACHE=%s\n' "$TOOL_CACHE" "$TOOL_CACHE" >> "$DIR/.env"
if [ "$KVM_HOST" = 1 ]; then
  printf 'FCVM_BIN=%s\nFCVM_KERNEL_PATH=%s\nFCVM_DATA_DIR=%s\nFCVM_SCRATCH_DIR=%s\nFCVM_TMPFS_DIR=%s\nDOLPHIN_CGROUP_SLICE=%s\n' \
    "$FCVM_BIN_PATH" "$FCVM_KERNEL_FILE" "$SCRATCH_DIR" "$SCRATCH_DIR" "$TMPFS_DIR" "$CGROUP_SLICE_DIR" >> "$DIR/.env"
fi
if [ "$NESTED_HOST" = 1 ]; then
  printf 'FCVM_SNAPSHOT_URLS_DIR=%s\n' "$SNAPSHOT_URLS_DIR" >> "$DIR/.env"
fi

# A prebuilt image lists the directories its toolchains live in (runner-app/images/), one per
# line, so a job's setup finds them already installed; Canonical's image has no such file. They
# go first on the PATH env.sh captured (sudo's secure_path, in .path), and that PATH goes into
# .env: the listener reads .env, not .path (only the service script runsvc.sh,
# which these hosts do not use, reads .path), so a PATH in .path alone never reached a job.
if [ -s /etc/github-app-runner/path ]; then
  EXTRA_PATH=$(paste -sd: /etc/github-app-runner/path)
  JOB_PATH=$(cat "$DIR/.path")
  printf '%s:%s\n' "$EXTRA_PATH" "$JOB_PATH" > "$DIR/.path"
  printf 'PATH=%s:%s\n' "$EXTRA_PATH" "$JOB_PATH" >> "$DIR/.env"
fi

if [ "$REGISTRATION" = jit ]; then
  # Runner.Listener consumes and removes ACTIONS_RUNNER_INPUT_JITCONFIG on startup. Pass it
  # directly so a supervising shell does not keep the credential or reuse it on a restart.
  printf '%s' "$BOOTSTRAP_CREDENTIAL" | sudo -u runner -H bash -c \
    'umask 077; ACTIONS_RUNNER_INPUT_JITCONFIG=$(cat) exec ./bin/Runner.Listener run'
  unset BOOTSTRAP_CREDENTIAL
else
  sudo -u runner -H ./run.sh
fi
echo "github-app-runner: job finished at $(date -Is); powering off"
