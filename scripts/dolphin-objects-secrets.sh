#!/bin/bash
# Load dolphin-labs' objects' Worker's runtime secrets from AWS into Cloudflare (dolphin-labs#5877).
#
#   scripts/dolphin-objects-secrets.sh staging       loads Worker dolphin-objects-stage
#   scripts/dolphin-objects-secrets.sh production    loads Worker dolphin-objects
#
# dolphin-labs moves the site's Durable Object classes out of its Worker into one of their own (web/objects-worker in
# dolphin-labs), so the site's Worker can have Version URLs for version pinning (#5851). The classes' code reads some of
# the site's secrets; the new Worker needs exactly those, each with the value the site's Worker has for the same
# environment, from the same source. dolphin-labs' deploy holds the move back until each is present
# (web/scripts/objects-move.mjs plan, which reads secret NAMES from Cloudflare and lists any missing), so run this
# after the deploy that first puts the objects' Worker's code on main, staging first, then production.
#
#   staging      workers-stage/dolphin-labs and workers-stage/dolphin-labs/terraform (the Dolphin account, as
#                workers-stage-secrets.sh dolphin-labs reads them): STAGE_NAMES below.
#   production   vercel-env/dolphin-labs/production (this account, the source of dolphin-labs-prod's own secrets,
#                vercel-env-secrets.tf): PROD_NAMES below; and, from the Dolphin account as workers-prod-secrets.sh
#                dolphin-labs reads them, therundown/api-key: THERUNDOWN_API_KEY, and dolphin-labs/sync-touch
#                (dolphin-sync-touch.tf): SYNC_TOUCH_SECRET, the bearer dolphin-labs-prod checks.
#
# Only those names are loaded, never the rest of a container; a name a source lacks, an empty value or a placeholder
# refuses the whole load before Cloudflare is called. The merged JSON is piped to `wrangler secret bulk`, so no value is
# on a command line, in a file or in this script's output; only names are printed. Production values only ever go to
# dolphin-objects, staging's only to dolphin-objects-stage.
set -euo pipefail
{ set +x; } 2>/dev/null

ENVIRONMENT=${1:?usage: dolphin-objects-secrets.sh staging|production}
ACCOUNT_ID=12ea67fb7ced068de03f35c22688e436
DOLPHIN_ACCOUNT_ID=484888470752

# The names dolphin-labs' objects read that are the site's secrets in each environment (objects-move.mjs plan prints
# them as "lacks the secrets ..."). A change there is a change here.
STAGE_NAMES="BALLDONTLIE_API_KEY CRON_SECRET KV_REST_API_TOKEN KV_REST_API_URL NEXT_PUBLIC_COMEBACK_ALERTS_CFB_ENABLED NEXT_PUBLIC_COMEBACK_ALERTS_NFL_ENABLED SYNC_TOUCH_SECRET VERCEL_ENV"
PROD_NAMES="BALLDONTLIE_API_KEY CRON_SECRET KV_REST_API_TOKEN KV_REST_API_URL NEXT_PUBLIC_COMEBACK_ALERTS_CFB_ENABLED NEXT_PUBLIC_COMEBACK_ALERTS_NFL_ENABLED"

case "$ENVIRONMENT" in
  staging) WORKER=dolphin-objects-stage ;;
  production) WORKER=dolphin-objects ;;
  *) echo "not an environment: $ENVIRONMENT (staging or production)" >&2; exit 2 ;;
esac

# A secret's string, read in this account, or in the Dolphin account through a one-hour session held only in a
# subshell's environment (never on a command line or on disk). Either fails closed, saying which container.
read_here() {
  aws secretsmanager get-secret-value --region us-west-1 --secret-id "$1" --query SecretString --output text 2>/dev/null \
    || { echo "could not read $1 in this account" >&2; return 1; }
}
read_dolphin() {
  local key secret token
  read -r key secret token < <(aws sts assume-role --role-arn "arn:aws:iam::$DOLPHIN_ACCOUNT_ID:role/OrganizationAccountAccessRole" \
    --role-session-name "dolphin-objects-secrets-$(id -un)" \
    --query 'Credentials.[AccessKeyId,SecretAccessKey,SessionToken]' --output text 2>/dev/null) || true
  if [[ -z "${key:-}" || -z "${secret:-}" || -z "${token:-}" || "$key" == None || "$token" == None ]]; then
    echo "no session in account $DOLPHIN_ACCOUNT_ID (assume-role of OrganizationAccountAccessRole failed)" >&2
    return 1
  fi
  (
    export AWS_ACCESS_KEY_ID="$key" AWS_SECRET_ACCESS_KEY="$secret" AWS_SESSION_TOKEN="$token"
    # Either profile variable makes the CLI ignore the session in the environment.
    unset AWS_PROFILE AWS_DEFAULT_PROFILE
    aws secretsmanager get-secret-value --region us-west-1 --secret-id "$1" --query SecretString --output text 2>/dev/null
  ) || { echo "could not read $1 in account $DOLPHIN_ACCOUNT_ID" >&2; return 1; }
}

if [[ "$ENVIRONMENT" == staging ]]; then
  FIRST=$(read_dolphin workers-stage/dolphin-labs) || exit 1
  SECOND=$(read_dolphin workers-stage/dolphin-labs/terraform) || exit 1
  THIRD="{}"
  NAMES=$STAGE_NAMES
else
  FIRST=$(read_here vercel-env/dolphin-labs/production) || exit 1
  SECOND=$(read_dolphin therundown/api-key) || exit 1
  THIRD=$(read_dolphin dolphin-labs/sync-touch) || exit 1
  NAMES="$PROD_NAMES SYNC_TOUCH_SECRET THERUNDOWN_API_KEY"
fi

# Pick exactly NAMES out of the sources (a name in two refuses); the object goes to stdout, names and refusals to stderr.
JSON=$(FIRST="$FIRST" SECOND="$SECOND" THIRD="$THIRD" NAMES="$NAMES" python3 -c '
import json, os, re, sys
merged = {}
owners = {}
for label in ("FIRST", "SECOND", "THIRD"):
    try:
        d = json.loads(os.environ[label])
    except ValueError:
        sys.exit("%s source: not JSON" % label.lower())
    if not isinstance(d, dict):
        sys.exit("%s source: not an object" % label.lower())
    for k in os.environ["NAMES"].split():
        if k not in d:
            continue
        v = d[k]
        if not isinstance(v, str) or not v.strip():
            sys.exit("empty value for %s" % k)
        if re.fullmatch(r"\[[A-Za-z _]{4,14}\]", v):
            sys.exit("%s is a placeholder, not a value" % k)
        if k in merged:
            sys.exit("%s is in more than one source: each name has one owner" % k)
        merged[k] = v
        owners[k] = label
if sys.argv[2] == "production":
    own = {"THERUNDOWN_API_KEY": "SECOND", "SYNC_TOUCH_SECRET": "THIRD"}
    for k, source in owners.items():
        if source != own.get(k, "FIRST"):
            sys.exit("%s is in the wrong production source" % k)
missing = sorted(set(os.environ["NAMES"].split()) - set(merged))
if missing:
    sys.exit("no source holds: " + ", ".join(missing))
print("loading %d names into %s: %s" % (len(merged), sys.argv[1], ", ".join(sorted(merged))), file=sys.stderr)
sys.stdout.write(json.dumps(merged))
' "$WORKER" "$ENVIRONMENT")
unset FIRST SECOND THIRD

export CLOUDFLARE_ACCOUNT_ID=$ACCOUNT_ID
CLOUDFLARE_API_TOKEN=$(read_here cloudflare-workers-deploy-token) || exit 1
if [[ -z "${CLOUDFLARE_API_TOKEN//[[:space:]]/}" || "$CLOUDFLARE_API_TOKEN" == None ]]; then
  echo "cloudflare-workers-deploy-token has no value" >&2
  exit 1
fi
export CLOUDFLARE_API_TOKEN

# npm and Wrangler discover configuration from their working directory and its parents.
workdir=$(mktemp -d "$HOME/.dolphin-objects.XXXXXXXX")
trap 'rm -rf -- "$workdir"' EXIT
cd "$workdir"
if ! printf '%s' "$JSON" | WRANGLER_WRITE_LOGS=false npx --yes wrangler@4.147.0 secret bulk --name "$WORKER" >/dev/null 2>&1; then
  echo "Wrangler could not load secrets into $WORKER" >&2
  exit 1
fi
echo "Loaded secrets into $WORKER"
