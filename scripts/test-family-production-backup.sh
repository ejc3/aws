#!/usr/bin/env bash
# Run credential-free backup plans with the AWS and Cloudflare providers from root init.
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd)
providers=$(realpath "${TF_DATA_DIR:-$root/.terraform}/providers")
test_root=$(mktemp -d)
trap 'rm -rf -- "$test_root"' EXIT

modules=(family-backup family-backup/modules/dump-bucket family-scratch-expiry app-account)
for module in "${modules[@]}"; do
  fixture="$test_root/$module"
  mkdir -p "$fixture/.terraform"
  cp "$root/modules/$module/"*.tf "$root/.terraform.lock.hcl" "$fixture/"
  cp -r "$root/modules/$module/tests" "$fixture/"
  find "$root/modules/$module" -maxdepth 1 -name '*.py' -exec cp {} "$fixture/" \;
  ln -s "$providers" "$fixture/.terraform/providers"
done

# Terraform 1.10 computes mock ARNs at apply time and respects prevent_destroy at teardown.
# Relax only disposal of the synthetic state. The root config and its safeguards are untouched.
find "$test_root/family-backup" -name '*.tf' -type f -exec \
  sed -i -E 's/^( *prevent_destroy *= *)true$/\1false/' {} +

for module in "${modules[@]}"; do
  fixture="$test_root/$module"
  env -i PATH="$PATH" TF_CLI_CONFIG_FILE=/dev/null AWS_EC2_METADATA_DISABLED=true AWS_CONFIG_FILE=/dev/null \
    AWS_SHARED_CREDENTIALS_FILE=/dev/null TF_IN_AUTOMATION=1 \
    terraform -chdir="$fixture" init -backend=false -plugin-dir="$providers" >/dev/null
  env -i PATH="$PATH" TF_CLI_CONFIG_FILE=/dev/null AWS_EC2_METADATA_DISABLED=true AWS_CONFIG_FILE=/dev/null \
    AWS_SHARED_CREDENTIALS_FILE=/dev/null TF_IN_AUTOMATION=1 \
    terraform -chdir="$fixture" test -no-color
done
