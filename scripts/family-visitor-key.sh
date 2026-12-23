#!/bin/bash
# The key by which Family's staging website tells the API who its visitor is, given to both sides without anybody seeing it
# (README.md, "Family staging's visitor key"). Run it on a jumpbox, from this repository.
#
#   scripts/family-visitor-key.sh load      makes the key if there is none, and gives it to the API and to the website's Worker
#   scripts/family-visitor-key.sh change    makes a new one: the API takes the new and the old, the Worker signs with the new.
#                                           A minute later run `load`, and the old one is good for nothing any more.
#
# `load` can be run again at any time, also after either was interrupted. The key is made here, goes through pipes and this shell's own
# variables, and is never an argument, in a file or on the screen. The record is workers-stage/family in this account
# (administration only); the API's copy is constellation/nonprod/family-visitor in the Family account.
set -euo pipefail
{ set +x; } 2>/dev/null
cd "$(dirname "$0")/.."

RECORD=workers-stage/family
API=constellation/nonprod/family-visitor
MODE=${1:-}
[[ $# == 1 && ( "$MODE" == load || "$MODE" == change ) ]] || { echo "usage: family-visitor-key.sh load|change" >&2; exit 2; }

recorded() { aws secretsmanager get-secret-value --region us-west-1 --secret-id "$RECORD" --version-stage "$1" --query SecretString --output text; }

make_key() {
  local made
  made=$(openssl rand -hex 32 | jq -Rce 'select(test("^[0-9a-f]{64}$")) | {FAMILY_VISITOR_KEY: .}')
  printf %s "$made" | aws secretsmanager put-secret-value --region us-west-1 --secret-id "$RECORD" \
    --secret-string file:///dev/stdin --query Name --output text >/dev/null
  echo "made a new key in $RECORD"
}

# The API's copy: the keys on stdin, newest first, as many as $1 says, or nothing is written.
give_api() {
  local keys account id secret token
  keys=$(jq -cse --argjson n "$1" 'map(.FAMILY_VISITOR_KEY)
    | if length == $n and (unique | length) == $n and all(.[]; type == "string" and test("^[0-9a-f]{64}$"))
      then {FAMILY_VISITOR_KEYS: join(",")} else error("the record does not hold what it should; nothing was given to the API") end')
  account=$(terraform output -json family_terraform | jq -r .account_id)
  [[ "$account" =~ ^[0-9]{12}$ ]] || { echo "no Family account in Terraform's outputs" >&2; return 1; }
  read -r id secret token < <(aws sts assume-role --role-arn "arn:aws:iam::${account}:role/OrganizationAccountAccessRole" \
    --role-session-name family-visitor-key --query 'Credentials.[AccessKeyId,SecretAccessKey,SessionToken]' --output text) || true
  # With no session nothing is written: this account's own credentials would write in the wrong account.
  [[ -n "${id:-}" && -n "${secret:-}" && -n "${token:-}" && "$token" != None ]] || { echo "no session in the Family account" >&2; return 1; }
  (
    export AWS_ACCESS_KEY_ID="$id" AWS_SECRET_ACCESS_KEY="$secret" AWS_SESSION_TOKEN="$token"
    unset AWS_PROFILE AWS_DEFAULT_PROFILE # either makes the CLI ignore the session
    printf %s "$keys" | aws secretsmanager put-secret-value --region us-west-1 --secret-id "$API" \
      --secret-string file:///dev/stdin --query Name --output text >/dev/null
  )
  echo "gave the API $1 of them in $API"
}

SAID=$(mktemp)
trap 'rm -f "$SAID"' EXIT
if ! recorded AWSCURRENT >/dev/null 2>"$SAID"; then
  # Only "there is no value" means that one may be made. Any other answer may hide a key that is in use.
  if [[ "$MODE" == change ]] || ! grep -q ResourceNotFoundException "$SAID"; then
    echo "could not read $RECORD:" >&2
    sed 's/^/  /' "$SAID" >&2
    exit 1
  fi
  make_key
elif [[ "$MODE" == change ]]; then
  make_key
fi

# The API first: it has to know a key before the Worker signs with it.
if [[ "$MODE" == change ]]; then
  { recorded AWSCURRENT && recorded AWSPREVIOUS; } | give_api 2
  sleep "${FAMILY_VISITOR_WAIT:-45}" # the API reads its copy again within 30 seconds
else
  recorded AWSCURRENT | give_api 1
fi
scripts/workers-stage-secrets.sh family
[[ "$MODE" == load ]] || echo "in a minute: scripts/family-visitor-key.sh load"
