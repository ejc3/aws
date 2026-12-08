#!/bin/bash
# Warm small Linux runner bootstrap (#1292): configures SLOTS persistent GitHub Actions runner
# listeners on one small spot host so seconds-long dolphin-labs checks start in ~1-2 s instead
# of waiting ~40 s for a fresh VM boot.
#
# Security boundary mirrors runner-app/bootstrap.sh:
# - Fetches one-shot repo registration token from instance-bound /github-runner/bootstrap/<iid>.
# - Deletes that SSM parameter BEFORE starting any runner service (no job ever sees it).
# - Runs only jobs for @@REPO@@ that explicitly request [@@LABELS@@].
# - Hard 13-hour poweroff backstop (reconcile rotates hosts cleanly every 12 hours).
set +x
set -euo pipefail
exec >>/var/log/github-runner-warm-tiny.log 2>&1

REPO='@@REPO@@'
LABELS='@@LABELS@@'
SLOTS='@@SLOTS@@'
RUNNER_VERSION='2.337.0'
RUNNER_SHA256='70920811a4f8ad4328818682bca5c6469c1c942fab52448868071d0063816613'
export AWS_DEFAULT_REGION=us-west-1 DEBIAN_FRONTEND=noninteractive

fail_poweroff() {
  local rc=$?
  trap - EXIT
  if [ "$rc" -ne 0 ]; then
    echo "warm-tiny: bootstrap failed (rc=$rc) at $(date -Is); powering off"
    sync || true
    shutdown -h now || true
  fi
  exit "$rc"
}
trap fail_poweroff EXIT

IMDS=http://169.254.169.254/latest
IMDS_TOKEN=$(curl -fsS -X PUT "$IMDS/api/token" -H 'X-aws-ec2-metadata-token-ttl-seconds: 300')
INSTANCE_ID=$(curl -fsS -H "X-aws-ec2-metadata-token: $IMDS_TOKEN" "$IMDS/meta-data/instance-id")
unset IMDS_TOKEN
echo "warm-tiny: booting $INSTANCE_ID for $REPO [$LABELS] ($SLOTS slots) at $(date -Is)"

echo 'DPkg::Lock::Timeout "300";' > /etc/apt/apt.conf.d/90github-app-runner-lock-timeout
PACKAGES=(python3-boto3 git curl jq unzip zip ca-certificates)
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

BASE=/home/runner/actions-runner
if [ "$(cat "$BASE/.runner-version" 2>/dev/null || true)" != "$RUNNER_VERSION" ]; then
  rm -rf "$BASE"
  mkdir -p "$BASE"
  curl -fsSL -o /tmp/actions-runner.tgz \
    "https://github.com/actions/runner/releases/download/v$RUNNER_VERSION/actions-runner-linux-x64-$RUNNER_VERSION.tar.gz"
  echo "$RUNNER_SHA256  /tmp/actions-runner.tgz" | sha256sum -c -
  tar xzf /tmp/actions-runner.tgz -C "$BASE"
  rm -f /tmp/actions-runner.tgz
  "$BASE/bin/installdependencies.sh"
  echo "$RUNNER_VERSION" > "$BASE/.runner-version"
  chown -R runner:runner "$BASE"
fi

TOOL_CACHE=/opt/hostedtoolcache
install -d -o runner -g runner "$TOOL_CACHE"

cat > /usr/local/bin/warm-tiny-cleanup.sh <<'HOOK'
#!/bin/bash
set -u
if [ -n "${RUNNER_TEMP:-}" ] && [ -d "$RUNNER_TEMP" ]; then
  find "$RUNNER_TEMP" -mindepth 1 -maxdepth 1 -exec rm -rf -- {} + 2>/dev/null || true
fi
exit 0
HOOK
chmod 755 /usr/local/bin/warm-tiny-cleanup.sh

REG_TOKEN=$(python3 - "$INSTANCE_ID" <<'PY'
import sys, time, boto3, botocore.exceptions
ssm = boto3.client('ssm')
name = f'/github-runner/bootstrap/{sys.argv[1]}'
for _ in range(60):
    try:
        value = ssm.get_parameter(Name=name, WithDecryption=True)['Parameter']['Value']
        break
    except ssm.exceptions.ParameterNotFound:
        time.sleep(2)
    except botocore.exceptions.ClientError as error:
        if error.response.get('Error', {}).get('Code') not in ('AccessDeniedException', 'AccessDenied'):
            raise
        time.sleep(2)
else:
    sys.exit('no bootstrap credential arrived')
ssm.delete_parameter(Name=name)
print(value)
PY
)

cat > /etc/systemd/system/warm-tiny-runner@.service <<'UNIT'
[Unit]
Description=GitHub Actions warm-tiny runner slot %i
After=network-online.target

[Service]
Type=simple
User=runner
Group=runner
WorkingDirectory=/home/runner/slot-%i
ExecStart=/home/runner/slot-%i/run.sh
Restart=on-failure
RestartSec=5
KillMode=process
KillSignal=SIGTERM
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
UNIT

for slot in $(seq 1 "$SLOTS"); do
  SLOT_DIR="/home/runner/slot-$slot"
  WORK_DIR="/home/runner/work-$slot"
  rm -rf "$SLOT_DIR"
  cp -a "$BASE" "$SLOT_DIR"
  install -d -o runner -g runner "$WORK_DIR"
  chown -R runner:runner "$SLOT_DIR"
  printf '%s' "$REG_TOKEN" | sudo -u runner -H bash -c \
    'cd "$1" && ACTIONS_RUNNER_INPUT_TOKEN=$(cat) exec ./config.sh --unattended --url "https://github.com/$2" --name "$3" --labels "$4" --replace --disableupdate --work "$5"' \
    _ "$SLOT_DIR" "$REPO" "warm-$INSTANCE_ID-$slot" "$LABELS" "$WORK_DIR"
  printf 'AGENT_TOOLSDIRECTORY=%s\nRUNNER_TOOL_CACHE=%s\nACTIONS_RUNNER_HOOK_JOB_COMPLETED=/usr/local/bin/warm-tiny-cleanup.sh\n' \
    "$TOOL_CACHE" "$TOOL_CACHE" >> "$SLOT_DIR/.env"
  if [ -s /etc/github-app-runner/path ]; then
    EXTRA_PATH=$(paste -sd: /etc/github-app-runner/path)
    JOB_PATH=$(cat "$SLOT_DIR/.path")
    printf '%s:%s\n' "$EXTRA_PATH" "$JOB_PATH" > "$SLOT_DIR/.path"
    printf 'PATH=%s:%s\n' "$EXTRA_PATH" "$JOB_PATH" >> "$SLOT_DIR/.env"
  fi
done
unset REG_TOKEN

systemctl daemon-reload
for slot in $(seq 1 "$SLOTS"); do
  systemctl enable --now "warm-tiny-runner@$slot.service"
done

# Belt-and-suspenders lifetime cap: reconcile normally drains and terminates at 12h.
systemd-run --unit=warm-tiny-hard-stop --on-active=13h /sbin/shutdown -h now || true

trap - EXIT
echo "warm-tiny: $INSTANCE_ID ready ($SLOTS slots active) at $(date -Is)"
