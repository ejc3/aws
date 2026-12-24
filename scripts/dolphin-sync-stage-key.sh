#!/bin/bash
# Give dolphin-labs' "Sync staging config" workflow the writers' secret of staging's sync (dolphin-labs#9601).
#
#   scripts/dolphin-sync-stage-key.sh        on a jumpbox; no arguments
#
# That workflow (dolphin-labs' .github/workflows/sync-stage-config.yml) sets one switch on dolphin-labs-stage and sends this
# value as a bearer, which the Worker checks against its own SYNC_TOUCH_SECRET. So it takes the Worker's value, from the
# same place: SYNC_TOUCH_SECRET in workers-stage/dolphin-labs (the Dolphin account, workers-stage-secrets.tf). It goes to
# the secret of that name in dolphin-labs' `cloudflare-deploy` environment, which admits `main` only
# (dolphin-labs-ci-logs.tf). Production's has its own name there and comes from Terraform (dolphin-sync-touch.tf).
#
# A script and not Terraform: a value Terraform reads is in its state, and reading this container would put every secret of
# the staging site there (write-only arguments need Terraform 1.11; this repository pins 1.10.3).
#
# Only that one name is read out of the container. The value goes to `gh` on stdin, so it is on no command line, in no file
# and not in this script's output. GitHub is called as the administration App (scripts/github-app-token.py), with a token
# for that one repository. Rotating staging's value: put the new one in the container, load both Workers
# (scripts/workers-stage-secrets.sh dolphin-labs, scripts/dolphin-objects-secrets.sh staging), then run this again.
set -euo pipefail
{ set +x; } 2>/dev/null

[[ $# -eq 0 ]] || { echo "usage: dolphin-sync-stage-key.sh (no arguments)" >&2; exit 2; }

DOLPHIN_ACCOUNT_ID=484888470752
CONTAINER=workers-stage/dolphin-labs
NAME=SYNC_TOUCH_SECRET
OWNER=dolphin-labs-hq
REPO=dolphin-labs
ENVIRONMENT=cloudflare-deploy

# The container's text, read through a one-hour session in the Dolphin account that lives only in a subshell's environment.
# With no whole session nothing is read: the caller's own credentials would read this account, which is not the source.
read_container() {
  local key secret token
  read -r key secret token < <(aws sts assume-role --role-arn "arn:aws:iam::$DOLPHIN_ACCOUNT_ID:role/OrganizationAccountAccessRole" \
    --role-session-name "dolphin-sync-stage-key-$(id -un)" \
    --query 'Credentials.[AccessKeyId,SecretAccessKey,SessionToken]' --output text) || true
  if [[ -z "${key:-}" || -z "${secret:-}" || -z "${token:-}" || "$key" == None || "$token" == None ]]; then
    echo "no session in account $DOLPHIN_ACCOUNT_ID (assume-role of OrganizationAccountAccessRole failed)" >&2
    return 1
  fi
  (
    export AWS_ACCESS_KEY_ID="$key" AWS_SECRET_ACCESS_KEY="$secret" AWS_SESSION_TOKEN="$token"
    # Either profile variable makes the CLI ignore the session in the environment.
    unset AWS_PROFILE AWS_DEFAULT_PROFILE
    exec aws secretsmanager get-secret-value --region us-west-1 --secret-id "$CONTAINER" --query SecretString --output text
  ) || { echo "could not read $CONTAINER in account $DOLPHIN_ACCOUNT_ID" >&2; return 1; }
}

ALL=$(read_container) || exit 1
VALUE=$(printf '%s' "$ALL" | python3 -c '
import json, re, sys
container, name = sys.argv[1:]
try:
    held = json.load(sys.stdin)
except ValueError:
    held = None
if not isinstance(held, dict):
    sys.exit("%s is not a JSON object" % container)
value = held.get(name)
if not isinstance(value, str) or not value.strip():
    sys.exit("%s holds no %s" % (container, name))
if re.fullmatch(r"\[[A-Za-z _]{4,14}\]", value):
    sys.exit("%s in %s is a placeholder, not a value" % (name, container))
sys.stdout.write(value)
' "$CONTAINER" "$NAME") || exit 1
unset ALL

GH_TOKEN=$("$(dirname "${BASH_SOURCE[0]}")/github-app-token.py" "$OWNER" --repos "$REPO") || exit 1
export GH_TOKEN
printf '%s' "$VALUE" | gh secret set "$NAME" --repo "$OWNER/$REPO" --env "$ENVIRONMENT"
unset VALUE GH_TOKEN
echo "Set $NAME in the $ENVIRONMENT environment of $OWNER/$REPO"
