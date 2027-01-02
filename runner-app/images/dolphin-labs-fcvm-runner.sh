#!/bin/bash
# Pre-baked ARM64 KVM runner image for dolphin-labs-hq/dolphin-labs (runner-app-image.tf, ejc3/aws#1391).
# Run as root on an ARM64 builder by runner-app/image-build.sh after bootstrap.sh's own install
# (the runner, its packages, the `runner` user and the tool cache). The versions are runner_app_images'
# pins, matching dolphin-labs' build/fcvm/layers.json and build/fcvm_setup_host.sh:
#
#   FCVM_VERSION        pinned ejc3/fcvm CLI version (verified via `fcvm --version`)
#   FCVM_REPO           GitHub owner/repo for ejc3/fcvm
#   FCVM_COMMIT         exact 40-char commit SHA of ejc3/fcvm to build
#   FCVM_RUST_TOOLCHAIN pinned Rust toolchain used to build fcvm + static musl fc-agent
#   RUSTUP_INIT_VERSION pinned official rustup-init release for aarch64-unknown-linux-gnu
#   RUSTUP_INIT_SHA256  SHA-256 of rustup-init (verified before execution)
#   KERNEL_RELEASE      ejc3/fcvm release tag carrying the guest kernel
#   KERNEL_ASSET        guest kernel asset filename
#   KERNEL_SHA256       SHA-256 of the guest kernel (verified before install to /opt/fcvm/vmlinux)
#   EXTRA_APT_PACKAGES  more Ubuntu packages, comma separated (optional)
#
# Pre-baking these artifacts plus Ubuntu 24.04 userns/UFFD sysctls, /dev/userfaultfd udev rule,
# subuid/subgid ranges, /etc/fcvm/rootfs-config.toml, and non-KVM runner-bundle assets (/opt/fcvm/assets)
# lets dolphin-labs' build/fcvm_setup_host.sh hit its fast-path (<1s) after bootstrap.sh mounts NVMe Btrfs.
set -euo pipefail

FCVM_BIN=${FCVM_BIN:-/usr/local/bin/fcvm}
KERNEL_PATH=${KERNEL_PATH:-/opt/fcvm/vmlinux}
CONFIG_PATH=${CONFIG_PATH:-/etc/fcvm/rootfs-config.toml}
PREBAKED_ASSETS_DIR=${PREBAKED_ASSETS_DIR:-/opt/fcvm/assets}
RUNTIME_ASSETS_DIR=${RUNTIME_ASSETS_DIR:-/mnt/btrfs/fcvm-assets}
RUNTIME_DATA_DIR=${RUNTIME_DATA_DIR:-/mnt/btrfs/fcvm-scratch}
RUNNER_USER=${RUNNER_USER:-runner}
RUNNER_HOME=${RUNNER_HOME:-/home/runner}
RUNNER_PATH_FILE=${RUNNER_PATH_FILE:-/etc/github-app-runner/path}
FUSE_CONF=${FUSE_CONF:-/etc/fuse.conf}
SYSCTL_FILE=${SYSCTL_FILE:-/etc/sysctl.d/99-fcvm.conf}
UDEV_RULE_FILE=${UDEV_RULE_FILE:-/etc/udev/rules.d/99-fcvm-userfaultfd.rules}
SUBUID_FILE=${SUBUID_FILE:-/etc/subuid}
SUBGID_FILE=${SUBGID_FILE:-/etc/subgid}
GITHUB_MIRROR=${GITHUB_MIRROR:-https://github.com}
RUSTUP_ARCHIVE_MIRROR=${RUSTUP_ARCHIVE_MIRROR:-https://static.rust-lang.org/rustup/archive}

# arm64 (the bare-metal KVM lane) unless the image's pins say x86_64 (the nested-virtualization lane).
EXPECTED_ARCH=${EXPECTED_ARCH:-arm64}
case "$EXPECTED_ARCH" in
  x86_64) RUST_ARCH=x86_64 ;;
  *) RUST_ARCH=aarch64 ;;
esac
MUSL_TARGET=$RUST_ARCH-unknown-linux-musl
RUSTUP_TRIPLE=$RUST_ARCH-unknown-linux-gnu

# Exact package set required by dolphin-labs build/fcvm_setup_host.sh + bootstrap.sh NVMe Btrfs setup.
FCVM_APT_PACKAGES=(
  btrfs-progs build-essential clang libclang-dev pkg-config libssl-dev libfuse3-dev fuse3
  musl-tools gperf busybox-static cpio xz-utils zstd git curl
  qemu-utils e2fsprogs parted podman uidmap fuse-overlayfs
  containernetworking-plugins slirp4netns iproute2 libseccomp-dev ca-certificates
)

get() { curl -fsSL --retry 3 --retry-all-errors "$@"; }

on_path() {
  mkdir -p "$(dirname "$RUNNER_PATH_FILE")"
  if ! grep -Fxq "$1" "$RUNNER_PATH_FILE" 2>/dev/null; then
    printf '%s\n' "$1" >> "$RUNNER_PATH_FILE"
  fi
}

version_matches() {
  python3 - "$1" "$2" <<'PY'
import re, sys
expected, output = sys.argv[1], sys.argv[2]
pat = re.compile(rf"(?<![0-9A-Za-z._-]){re.escape(expected)}(?![0-9A-Za-z._-])")
raise SystemExit(0 if pat.search(output) else 1)
PY
}

verify_host_arch() {
  case "$EXPECTED_ARCH/$(uname -m)" in
    arm64/aarch64|arm64/arm64|x86_64/x86_64) ;;
    *)
      echo "dolphin-labs-fcvm-runner: FATAL: expected $EXPECTED_ARCH builder, got $(uname -m)" >&2
      return 1
      ;;
  esac
}

install_packages() {
  apt-get -o DPkg::Lock::Timeout=300 update -q
  local extra=()
  # What the newer fcvm the x86 image pins also needs: nft for its TUN stack, skopeo for container images.
  if [ "$EXPECTED_ARCH" = x86_64 ]; then extra=(nftables skopeo); fi
  # The packing host's image names its own: those two and what its supervisor runs on.
  if [ -n "${EXTRA_APT_PACKAGES:-}" ]; then IFS=, read -ra extra <<<"$EXTRA_APT_PACKAGES"; fi
  DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 install -y -q --no-install-recommends \
    "${FCVM_APT_PACKAGES[@]}" "${extra[@]}"
}

install_kernel() {
  local work_tmp tmp_kernel kernel_dir url
  work_tmp=$(mktemp -d "${TMPDIR:-/tmp}/fcvm-kernel.XXXXXX")
  trap "rm -rf $(printf '%q' "$work_tmp"); trap - RETURN" RETURN
  tmp_kernel="$work_tmp/vmlinux"
  url="${GITHUB_MIRROR}/${FCVM_REPO}/releases/download/${KERNEL_RELEASE}/${KERNEL_ASSET}"
  get -o "$tmp_kernel" "$url"
  printf '%s  %s\n' "$KERNEL_SHA256" "$tmp_kernel" | sha256sum -c -
  kernel_dir=$(dirname "$KERNEL_PATH")
  install -d -m 0755 "$kernel_dir"
  install -m 0644 "$tmp_kernel" "$KERNEL_PATH"
}

install_rust_and_fcvm() {
  verify_host_arch
  local work_tmp rustup_init cargo_bin src_dir fcvm_bin_dir fc_agent_bin kernel_dir
  local built_fcvm built_agent built_ver built_bsha built_asha
  work_tmp=$(mktemp -d "${TMPDIR:-/tmp}/fcvm-build.XXXXXX")
  trap "rm -rf $(printf '%q' "$work_tmp"); trap - RETURN" RETURN

  rustup_init="$work_tmp/rustup-init"
  get -o "$rustup_init" "${RUSTUP_ARCHIVE_MIRROR}/${RUSTUP_INIT_VERSION}/${RUSTUP_TRIPLE}/rustup-init"
  printf '%s  %s\n' "$RUSTUP_INIT_SHA256" "$rustup_init" | sha256sum -c -
  chmod 0755 "$rustup_init"

  chown -R "$RUNNER_USER:$RUNNER_USER" "$work_tmp"
  mkdir -p "$RUNNER_HOME"
  chown "$RUNNER_USER:$RUNNER_USER" "$RUNNER_HOME"

  cargo_bin="$RUNNER_HOME/.cargo/bin"
  sudo -u "$RUNNER_USER" -H "$rustup_init" -y --profile minimal --default-toolchain "$FCVM_RUST_TOOLCHAIN" --no-modify-path
  sudo -u "$RUNNER_USER" -H "$cargo_bin/rustup" toolchain install "$FCVM_RUST_TOOLCHAIN" --profile minimal
  sudo -u "$RUNNER_USER" -H "$cargo_bin/rustup" target add --toolchain "$FCVM_RUST_TOOLCHAIN" "$MUSL_TARGET"

  src_dir="$work_tmp/fcvm-src"
  sudo -u "$RUNNER_USER" -H git init -q "$src_dir"
  sudo -u "$RUNNER_USER" -H git -C "$src_dir" remote add origin "${GITHUB_MIRROR}/${FCVM_REPO}.git"
  sudo -u "$RUNNER_USER" -H git -C "$src_dir" fetch --depth 1 --no-tags origin "$FCVM_COMMIT"
  sudo -u "$RUNNER_USER" -H git -C "$src_dir" checkout -q --detach FETCH_HEAD
  local actual_commit
  actual_commit=$(sudo -u "$RUNNER_USER" -H git -C "$src_dir" rev-parse HEAD)
  if [ "$actual_commit" != "$FCVM_COMMIT" ]; then
    echo "dolphin-labs-fcvm-runner: FATAL: checked out commit $actual_commit != pinned $FCVM_COMMIT" >&2
    return 1
  fi

  sudo -u "$RUNNER_USER" -H bash -c \
    'set -euo pipefail; cd "$1"; "$2" +"$3" build --locked --release -p fcvm; "$2" +"$3" build --locked --release -p fc-agent --target "$4"' \
    _ "$src_dir" "$cargo_bin/cargo" "$FCVM_RUST_TOOLCHAIN" "$MUSL_TARGET"

  built_fcvm="$src_dir/target/release/fcvm"
  built_agent="$src_dir/target/${MUSL_TARGET}/release/fc-agent"
  built_ver=$("$built_fcvm" --version 2>&1)
  if ! version_matches "$FCVM_VERSION" "$built_ver"; then
    echo "dolphin-labs-fcvm-runner: FATAL: built fcvm --version ($built_ver) does not match pinned $FCVM_VERSION" >&2
    return 1
  fi

  fcvm_bin_dir=$(dirname "$FCVM_BIN")
  fc_agent_bin="$fcvm_bin_dir/fc-agent"
  kernel_dir=$(dirname "$KERNEL_PATH")
  install -d -m 0755 "$fcvm_bin_dir" "$kernel_dir"
  install -m 0755 "$built_fcvm" "$FCVM_BIN"
  install -m 0755 "$built_agent" "$fc_agent_bin"

  built_bsha=$(sha256sum "$FCVM_BIN" | awk '{print $1}')
  built_asha=$(sha256sum "$fc_agent_bin" | awk '{print $1}')
  printf '%s %s %s\n' "$FCVM_COMMIT" "$built_bsha" "$built_asha" > "$kernel_dir/.fcvm-install-stamp"
  chmod 0644 "$kernel_dir/.fcvm-install-stamp"

  # Trim cargo crate download caches so the AMI snapshot stays lean; keep rustup/cargo binaries for jobs.
  rm -rf "$RUNNER_HOME/.cargo/registry/cache" "$RUNNER_HOME/.cargo/registry/src" "$RUNNER_HOME/.cargo/git/checkouts"
  on_path "$cargo_bin"
}

configure_host_sysctls_and_identity() {
  mkdir -p "$(dirname "$FUSE_CONF")" "$(dirname "$SYSCTL_FILE")" "$(dirname "$UDEV_RULE_FILE")"
  if ! grep -Eq '^[[:space:]]*user_allow_other[[:space:]]*$' "$FUSE_CONF" 2>/dev/null; then
    printf 'user_allow_other\n' >> "$FUSE_CONF"
  fi

  cat > "$SYSCTL_FILE" <<'SYSCTL_EOF'
# Ubuntu 24.04 userns, UFFD snapshot paging, and guest networking sysctls for ejc3/fcvm (ejc3/aws#1391).
kernel.apparmor_restrict_unprivileged_userns = 0
kernel.unprivileged_userns_clone = 1
vm.unprivileged_userfaultfd = 1
net.ipv4.conf.all.forwarding = 1
net.ipv4.ping_group_range = 0 2147483647
SYSCTL_EOF
  chmod 0644 "$SYSCTL_FILE"

  printf 'KERNEL=="userfaultfd", MODE="0666"\n' > "$UDEV_RULE_FILE"
  chmod 0644 "$UDEV_RULE_FILE"

  local need_subuid=0 need_subgid=0
  awk -F: -v u="$RUNNER_USER" '$1 == u { found=1 } END { exit !found }' "$SUBUID_FILE" 2>/dev/null || need_subuid=1
  awk -F: -v u="$RUNNER_USER" '$1 == u { found=1 } END { exit !found }' "$SUBGID_FILE" 2>/dev/null || need_subgid=1
  if [ "$need_subuid" -eq 1 ] || [ "$need_subgid" -eq 1 ]; then
    local next_start next_end
    next_start=$(python3 - "$SUBUID_FILE" "$SUBGID_FILE" <<'PY'
import sys
from pathlib import Path

max_end = 100000
for raw_path in sys.argv[1:3]:
    p = Path(raw_path)
    if not p.is_file():
        continue
    for raw in p.read_text(encoding="utf-8").splitlines():
        parts = raw.strip().split(":")
        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
            end = int(parts[1]) + int(parts[2])
            if end > max_end:
                max_end = end
aligned = ((max_end + 65535) // 65536) * 65536
print(max(100000, aligned))
PY
)
    next_end=$((next_start + 65535))
    if [ "$need_subuid" -eq 1 ]; then
      usermod --add-subuids "${next_start}-${next_end}" "$RUNNER_USER"
    fi
    if [ "$need_subgid" -eq 1 ]; then
      usermod --add-subgids "${next_start}-${next_end}" "$RUNNER_USER"
    fi
  fi
}

render_fcvm_config() {
  local src=$1 dst=$2 assets_dir=$3 data_dir=$4
  python3 - "$src" "$dst" "$assets_dir" "$data_dir" <<'PY'
import json
import re
import sys
from pathlib import Path

src, dst, assets_dir, data_dir = sys.argv[1:5]
text = Path(src).read_text(encoding="utf-8")
text, n_assets = re.subn(r'(?m)^assets_dir\s*=\s*".*"$', lambda _: f"assets_dir = {json.dumps(assets_dir)}", text, count=1)
text, n_data = re.subn(r'(?m)^data_dir\s*=\s*".*"$', lambda _: f"data_dir = {json.dumps(data_dir)}", text, count=1)
if n_assets != 1 or n_data != 1:
    raise SystemExit(f"failed to patch rootfs-config.toml (assets_dir={n_assets}, data_dir={n_data})")
Path(dst).write_text(text, encoding="utf-8")
PY
}

configure_fcvm_config_and_assets() {
  local work_tmp gen_dir cfg_dir stage_cfg bundle_tmp
  work_tmp=$(mktemp -d "${TMPDIR:-/tmp}/fcvm-cfg.XXXXXX")
  trap "rm -rf $(printf '%q' "$work_tmp"); trap - RETURN" RETURN

  gen_dir="$work_tmp/gen"
  mkdir -p "$gen_dir/fcvm"
  FCVM_CONFIG_DIR="$gen_dir" "$FCVM_BIN" setup --generate-config --force >/dev/null

  cfg_dir=$(dirname "$CONFIG_PATH")
  install -d -m 0755 "$cfg_dir"
  render_fcvm_config "$gen_dir/fcvm/rootfs-config.toml" "$work_tmp/runtime.toml" "$RUNTIME_ASSETS_DIR" "$RUNTIME_DATA_DIR"
  install -m 0644 "$work_tmp/runtime.toml" "$CONFIG_PATH"

  # Pre-stage non-KVM runner-bundle assets (default kernel, pasta, libseccomp, Firecracker, fc-agent initrd)
  # under /opt/fcvm/assets so bootstrap.sh copies them into fresh NVMe Btrfs (/mnt/btrfs/fcvm-assets) at boot.
  install -d -m 0755 "$PREBAKED_ASSETS_DIR"
  stage_cfg="$work_tmp/stage.toml"
  bundle_tmp="$work_tmp/bundle"
  render_fcvm_config "$gen_dir/fcvm/rootfs-config.toml" "$stage_cfg" "$PREBAKED_ASSETS_DIR" "$work_tmp/data"
  CARGO_HOME="$RUNNER_HOME/.cargo" RUSTUP_HOME="$RUNNER_HOME/.rustup" PATH="$RUNNER_HOME/.cargo/bin:$PATH" \
    "$FCVM_BIN" setup --runner-bundle "$bundle_tmp" --config "$stage_cfg"
  # That setup builds with cargo, as root, in the runner's own Cargo home: a job's cargo then fails with
  # "Permission denied" on a crate root left there.
  chown -R "$RUNNER_USER:$RUNNER_USER" "$RUNNER_HOME/.cargo" "$RUNNER_HOME/.rustup"
  chown -R "$RUNNER_USER:$RUNNER_USER" "$PREBAKED_ASSETS_DIR"
}

main() {
  : "${FCVM_VERSION:?}" "${FCVM_REPO:?}" "${FCVM_COMMIT:?}" "${FCVM_RUST_TOOLCHAIN:?}"
  : "${RUSTUP_INIT_VERSION:?}" "${RUSTUP_INIT_SHA256:?}"
  : "${KERNEL_RELEASE:?}" "${KERNEL_ASSET:?}" "${KERNEL_SHA256:?}"
  verify_host_arch
  install_packages
  install_kernel
  install_rust_and_fcvm
  configure_host_sysctls_and_identity
  configure_fcvm_config_and_assets
}

# The tests source this file for one function at a time.
if [ "${IMAGE_SCRIPT_FUNCTIONS_ONLY:-}" != 1 ]; then
  main
fi
