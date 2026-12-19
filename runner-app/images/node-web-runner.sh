#!/bin/bash
# The Node web runner images' toolchains (runner-app-image.tf: dolphin-labs-runner, dolphin-films-runner,
# dolphin-maps-runner, colton-games-runner), run as root on the builder by runner-app/image-build.sh, after
# bootstrap.sh's own install (the runner, its packages, the `runner` user and the tool cache). The
# versions are runner_app_images' pins, exported by the builder's user data:
#
#   NODE_MAJOR           required; the newest Node of it, in the tool cache where actions/setup-node finds it
#   PYTHON_VERSIONS      optional, comma-separated minors (3.11,3.12); the newest build of each from
#                        actions/python-versions, in the tool cache where actions/setup-python finds it
#   PLAYWRIGHT_VERSION   optional, with PLAYWRIGHT_BROWSERS (comma-separated: chromium,webkit); those
#                        browsers' system libraries, and the browsers in the runner's ~/.cache/ms-playwright
#   APT_PACKAGES         optional, comma-separated Ubuntu packages a job installs with apt-get
#   RUST_TOOLCHAIN       optional, with RUST_COMPONENTS and RUST_TARGETS (comma-separated, either may
#                        be left out): rustup in the runner's home with that toolchain as its
#                        default, as the repo's rust-toolchain.toml names it, and ~/.cargo/bin first
#                        on a job's PATH (bootstrap.sh reads /etc/github-app-runner/path)
#   WASM_BINDGEN_VERSION optional, with RUST_TOOLCHAIN: wasm-bindgen-cli at exactly that version in
#                        ~/.cargo/bin, as the repo's Cargo.toml pins the wasm-bindgen crate
#   SWIFT_VERSION        optional, with SWIFT_SHA256: swift.org's x86_64 Ubuntu toolchain of that release,
#                        checked against SWIFT_SHA256 (the repo's pin), in /opt/swift-<version> with its
#                        usr/bin on a job's PATH, and the Ubuntu packages it needs to build and link
#   DOLPHIN_CI_AGENT_URL optional, with DOLPHIN_CI_AGENT_SHA256: the CI pool's job profiler (dolphin-labs
#                        dolphin-ci/agent, built by its package.sh), an s3:// or https:// tarball checked against
#                        the pinned sha256, in /opt/dolphin-ci-agent, and its two job hooks named in
#                        /etc/github-app-runner/env, which bootstrap.sh adds to the runner's .env
#
# Each goes where the repo's own setup step looks before it downloads (rustup and wasm-bindgen: on
# the job's PATH), so a job finds it and skips that download. A job that does not find what it asks for (an image built before a version changed)
# installs it as on Canonical's image: an image that falls behind is only slower, never different.
set -euo pipefail

TOOL_CACHE=${TOOL_CACHE:-/opt/hostedtoolcache}  # bootstrap.sh's; jobs see it as RUNNER_TOOL_CACHE
TOOL_ARCH=x64                                   # the tool cache's name for x86_64 (Node's os.arch())
NODE_MIRROR=${NODE_MIRROR:-https://nodejs.org/dist}
PYTHON_MANIFEST=${PYTHON_MANIFEST:-https://raw.githubusercontent.com/actions/python-versions/main/versions-manifest.json}
UBUNTU_RELEASE=${UBUNTU_RELEASE:-24.04}
RUNNER_HOME=${RUNNER_HOME:-/home/runner}
RUSTUP_INIT_URL=${RUSTUP_INIT_URL:-https://sh.rustup.rs}
RUNNER_PATH_FILE=${RUNNER_PATH_FILE:-/etc/github-app-runner/path}  # bootstrap.sh reads it, a directory a line
SWIFT_MIRROR=${SWIFT_MIRROR:-https://download.swift.org}
SWIFT_ROOT=${SWIFT_ROOT:-/opt}
DOLPHIN_CI_AGENT_DIR=${DOLPHIN_CI_AGENT_DIR:-/opt/dolphin-ci-agent}
RUNNER_ENV_FILE=${RUNNER_ENV_FILE:-/etc/github-app-runner/env}    # bootstrap.sh adds its lines to the runner's .env
# What swift.org's toolchain needs on Ubuntu 24.04 to build and link a package (its list, less what only lldb,
# the REPL and C interop use).
SWIFT_APT="binutils libc6-dev libcurl4t64 libgcc-13-dev libncurses6 libsqlite3-0 libstdc++-13-dev libxml2 libuuid1 zlib1g-dev"

get() { curl -fsSL --retry 3 --retry-all-errors "$@"; }

# A directory first on every job's PATH (bootstrap.sh joins the file's lines in order).
on_path() { mkdir -p "$(dirname "$RUNNER_PATH_FILE")"; printf '%s\n' "$1" >> "$RUNNER_PATH_FILE"; }

# "a,b" -> "a b", for the pins that are lists (a pin cannot hold a space).
words() { printf '%s' "${1//,/ }"; }

install_node() {
  # The newest Node of the pinned major, checked against nodejs.org's SHASUMS256.txt, laid out as
  # @actions/tool-cache cacheDir('node', version) writes it: node/<version>/x64 and x64.complete.
  # setup-node looks there first (tc.find('node', <its node-version>)) unless check-latest is set.
  local version name dir
  version=$(get "$NODE_MIRROR/index.json" \
    | jq -r --arg major "v$NODE_MAJOR." '[.[] | select(.version | startswith($major))][0].version')
  [[ $version =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "no Node $NODE_MAJOR release listed" >&2; return 1; }
  name=node-$version-linux-x64.tar.gz
  get -o "$TMPDIR/$name" "$NODE_MIRROR/$version/$name"
  get "$NODE_MIRROR/$version/SHASUMS256.txt" | grep " $name\$" | (cd "$TMPDIR" && sha256sum -c -)
  dir=$TOOL_CACHE/node/${version#v}/$TOOL_ARCH
  rm -rf "$dir" "$dir.complete"
  mkdir -p "$dir"
  tar -xzf "$TMPDIR/$name" -C "$dir" --strip-components=1
  touch "$dir.complete"
  rm -f "$TMPDIR/$name"
  NODE_BIN=$dir/bin
}

install_python() {
  # The newest stable build of each pinned minor for this Ubuntu release, from the manifest
  # actions/setup-python itself downloads from, installed by that build's own setup.sh into
  # Python/<version>/x64 (with x64.complete), where setup-python's tc.find looks first.
  local minor version url manifest
  manifest=$(mktemp)
  get -o "$manifest" "$PYTHON_MANIFEST"
  for minor in $(words "$PYTHON_VERSIONS"); do
    read -r version url < <(jq -r --arg minor "$minor." --arg release "$UBUNTU_RELEASE" --arg arch "$TOOL_ARCH" '
      [.[] | select(.stable and (.version | startswith($minor)))
           | {version, file: ([.files[] | select(.platform == "linux" and .platform_version == $release
                                                 and .arch == $arch)][0])}
           | select(.file)][0] | "\(.version) \(.file.download_url)"' "$manifest")
    [[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "no Python $minor build for $UBUNTU_RELEASE" >&2; return 1; }
    rm -rf "$TMPDIR/python-$version"
    mkdir -p "$TMPDIR/python-$version"
    get "$url" | tar -xz -C "$TMPDIR/python-$version"
    (cd "$TMPDIR/python-$version" && env -u AGENT_TOOLSDIRECTORY RUNNER_TOOL_CACHE="$TOOL_CACHE" bash ./setup.sh)
    rm -rf "$TMPDIR/python-$version"
  done
  rm -f "$manifest"
}

install_apt_packages() {
  # shellcheck disable=SC2046 # one word per package
  apt-get install -y -q --no-install-recommends $(words "$APT_PACKAGES")
}

install_playwright() {
  # The browsers' system libraries, as `playwright install --with-deps` installs them, and the
  # browsers themselves in the runner's cache: Playwright keeps each browser under its revision,
  # so a job whose Playwright wants another revision downloads it as usual.
  local browsers
  browsers=$(words "$PLAYWRIGHT_BROWSERS")
  # shellcheck disable=SC2086 # one word per browser
  PATH="$NODE_BIN:$PATH" npx -y "playwright@$PLAYWRIGHT_VERSION" install-deps $browsers
  # shellcheck disable=SC2086
  sudo -u runner -H env PATH="$NODE_BIN:$PATH" npx -y "playwright@$PLAYWRIGHT_VERSION" install $browsers
}

install_rust() {
  # rustup in the runner's home, as a job's own setup would put it (as imagine-runner.sh does), the
  # pinned toolchain its default with its components and targets; then wasm-bindgen-cli, built by
  # that toolchain. ~/.cargo/bin goes first on every job's PATH.
  local cargo_bin=$RUNNER_HOME/.cargo/bin
  get -o "$TMPDIR/rustup-init.sh" "$RUSTUP_INIT_URL"
  chmod a+r "$TMPDIR/rustup-init.sh"
  sudo -u runner -H sh "$TMPDIR/rustup-init.sh" -y --profile minimal --default-toolchain none --no-modify-path
  rm -f "$TMPDIR/rustup-init.sh"
  sudo -u runner -H "$cargo_bin/rustup" toolchain install "$RUST_TOOLCHAIN" --profile minimal \
    ${RUST_COMPONENTS:+--component "$RUST_COMPONENTS"} ${RUST_TARGETS:+--target "$RUST_TARGETS"}
  sudo -u runner -H "$cargo_bin/rustup" default "$RUST_TOOLCHAIN"
  if [ -n "${WASM_BINDGEN_VERSION:-}" ]; then
    sudo -u runner -H "$cargo_bin/cargo" install wasm-bindgen-cli --version "$WASM_BINDGEN_VERSION" --locked
  fi
  on_path "$cargo_bin"
}

install_swift() {
  # swift.org's x86_64 Ubuntu build of the pinned release, checked against the pinned sha256 (swift.org publishes
  # PGP signatures, not checksums: the repo checked the signature when it set the pin), in /opt/swift-<version>.
  local name="swift-$SWIFT_VERSION-RELEASE-ubuntu$UBUNTU_RELEASE"
  local dir="$SWIFT_ROOT/swift-$SWIFT_VERSION"
  # shellcheck disable=SC2086 # one word per package
  apt-get install -y -q --no-install-recommends $SWIFT_APT
  get -o "$TMPDIR/$name.tar.gz" \
    "$SWIFT_MIRROR/swift-$SWIFT_VERSION-release/ubuntu${UBUNTU_RELEASE//./}/swift-$SWIFT_VERSION-RELEASE/$name.tar.gz"
  echo "$SWIFT_SHA256  $TMPDIR/$name.tar.gz" | sha256sum -c -
  rm -rf "$dir"
  mkdir -p "$dir"
  tar -xzf "$TMPDIR/$name.tar.gz" -C "$dir" --strip-components=1
  rm -f "$TMPDIR/$name.tar.gz"
  on_path "$dir/usr/bin"
}

install_dolphin_ci_agent() {
  # The tarball holds one top directory: bin/dolphin-ci-agent (static) and hooks/. An s3:// object is read with
  # the builder's own role (runner-app-image.tf grants it that one prefix); anything else goes through curl.
  local tarball="$TMPDIR/dolphin-ci-agent.tar.gz"
  case $DOLPHIN_CI_AGENT_URL in
    s3://*)
      python3 - "$DOLPHIN_CI_AGENT_URL" "$tarball" <<'PY'
import sys

import boto3

bucket, _, key = sys.argv[1][len("s3://"):].partition("/")
boto3.client("s3").download_file(bucket, key, sys.argv[2])
PY
      ;;
    *) get -o "$tarball" "$DOLPHIN_CI_AGENT_URL" ;;
  esac
  echo "$DOLPHIN_CI_AGENT_SHA256  $tarball" | sha256sum -c -
  rm -rf "$DOLPHIN_CI_AGENT_DIR"
  mkdir -p "$DOLPHIN_CI_AGENT_DIR"
  tar -xzf "$tarball" -C "$DOLPHIN_CI_AGENT_DIR" --strip-components=1 --no-same-owner
  rm -f "$tarball"
  # It runs here: the binary is for this machine. With no command it prints its usage and exits 1.
  if ! { "$DOLPHIN_CI_AGENT_DIR/bin/dolphin-ci-agent" 2>&1 || true; } | grep -q '^dolphin-ci-agent: usage: '; then
    echo "dolphin-ci-agent does not run on this machine" >&2
    return 1
  fi
  mkdir -p "$(dirname "$RUNNER_ENV_FILE")"
  printf '%s\n' "ACTIONS_RUNNER_HOOK_JOB_STARTED=$DOLPHIN_CI_AGENT_DIR/hooks/job-started.sh" \
    "ACTIONS_RUNNER_HOOK_JOB_COMPLETED=$DOLPHIN_CI_AGENT_DIR/hooks/job-completed.sh" >> "$RUNNER_ENV_FILE"
}

main() {
  : "${NODE_MAJOR:?}"
  if [ -n "${PLAYWRIGHT_VERSION:-}" ] || [ -n "${PLAYWRIGHT_BROWSERS:-}" ]; then
    : "${PLAYWRIGHT_VERSION:?set with PLAYWRIGHT_BROWSERS}" "${PLAYWRIGHT_BROWSERS:?set with PLAYWRIGHT_VERSION}"
  fi
  if [ -n "${RUST_COMPONENTS:-}${RUST_TARGETS:-}${WASM_BINDGEN_VERSION:-}" ]; then
    : "${RUST_TOOLCHAIN:?set with RUST_COMPONENTS, RUST_TARGETS or WASM_BINDGEN_VERSION}"
  fi
  if [ -n "${SWIFT_VERSION:-}" ] || [ -n "${SWIFT_SHA256:-}" ]; then
    : "${SWIFT_VERSION:?set with SWIFT_SHA256}" "${SWIFT_SHA256:?set with SWIFT_VERSION}"
  fi
  if [ -n "${DOLPHIN_CI_AGENT_URL:-}" ] || [ -n "${DOLPHIN_CI_AGENT_SHA256:-}" ]; then
    : "${DOLPHIN_CI_AGENT_URL:?set with DOLPHIN_CI_AGENT_SHA256}" "${DOLPHIN_CI_AGENT_SHA256:?set with DOLPHIN_CI_AGENT_URL}"
  fi
  TMPDIR=${TMPDIR:-/tmp}
  [ -z "${APT_PACKAGES:-}" ] || install_apt_packages
  install_node
  [ -z "${PYTHON_VERSIONS:-}" ] || install_python
  [ -z "${PLAYWRIGHT_VERSION:-}" ] || install_playwright
  [ -z "${RUST_TOOLCHAIN:-}" ] || install_rust
  [ -z "${SWIFT_VERSION:-}" ] || install_swift
  [ -z "${DOLPHIN_CI_AGENT_URL:-}" ] || install_dolphin_ci_agent
  chown -R runner:runner "$TOOL_CACHE"
}

# The tests source this file for one function at a time.
if [ "${IMAGE_SCRIPT_FUNCTIONS_ONLY:-}" != 1 ]; then
  main
fi
