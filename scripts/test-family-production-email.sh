#!/usr/bin/env bash
# Run provider-mocked SES plans with the providers already installed by root init.
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd)
providers=$(realpath "${TF_DATA_DIR:-$root/.terraform}/providers")
test_root=$(mktemp -d)
trap 'rm -rf -- "$test_root"' EXIT

for module in app-account family-production-email; do
  fixture="$test_root/$module"
  mkdir -p "$fixture/.terraform"
  cp "$root/modules/$module/"*.tf "$fixture/"
  cp -r "$root/modules/$module/tests" "$fixture/"
  cp "$root/.terraform.lock.hcl" "$fixture/"
  ln -s "$providers" "$fixture/.terraform/providers"
  env -i PATH="$PATH" TF_CLI_CONFIG_FILE=/dev/null AWS_EC2_METADATA_DISABLED=true AWS_CONFIG_FILE=/dev/null \
    AWS_SHARED_CREDENTIALS_FILE=/dev/null TF_IN_AUTOMATION=1 \
    terraform -chdir="$fixture" test
done
