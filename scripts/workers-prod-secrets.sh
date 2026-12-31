#!/bin/bash
# Load a PRODUCTION Worker's runtime secrets from AWS into Cloudflare.
#
#   scripts/workers-prod-secrets.sh SITE          e.g. colton-games -> loads Worker colton-games-prod
#
# Source of truth (workers-prod-secrets.tf), both JSON of variable name -> value:
#   workers-prod/SITE             what an administrator put (values Terraform does not hold)
#   workers-prod/SITE/terraform   what Terraform writes (the same values it writes to Vercel production)
# The two are merged; a name in both, an empty value or a placeholder refuses the whole load before Cloudflare is called.
# dolphin-maps' two are both in the Dolphin account and read there through OrganizationAccountAccessRole, as
# workers-stage-secrets.sh reads the Dolphin sites' staging containers: workers-prod/dolphin-maps (out of band; the container
# is dolphin-labs-hq/dolphin-aws secrets.tf's) and workers-prod/dolphin-maps/terraform (the moderation key, written by
# dolphin-maps-moderation.tf here through aws.dolphin).
# dolphin-maps also gets dolphin-maps/musickit (Apple Music's developer-token key, dolphin-maps-musickit.tf), kept in THIS
# account and read with the caller's own credentials; while it has no value the load goes on without it.
# lights and dolphin-maps also get SITE/apple-key as the four APNS_ names (lights-apple-key.tf, dolphin-maps-apple-key.tf).
# lights also gets lights/tracking-api-key (the 17TRACK key, in THIS account) as LIGHTS_TRACKING_API_KEY, but only while
# scripts/lights-tracking-site.txt says production; while it has no value the load goes on without it.
# The merged JSON is piped to `wrangler secret bulk`, so no value is on a command line, in a file or in this script's
# output; only names are printed. Run it AFTER the site's own deploy has finished: a secret change made while a deploy is
# uploading can be lost when that deploy activates.
#
# dolphin-labs-prod reads the two scorebook fetch keys straight from the Dolphin news functions’
# source secrets, TheRundown's key (THERUNDOWN_API_KEY, for its lines: dolphin-labs #2205) from the Dolphin
# account's therundown/api-key, the sync's writers' bearer (SYNC_TOUCH_SECRET: dolphin-labs #5536) from
# dolphin-labs/sync-touch (dolphin-sync-touch.tf here), the value the Dolphin functions send, and the key of the sync's
# switches (SYNC_CONFIG_SECRET: dolphin-labs #9449) from dolphin-labs/sync-config (dolphin-sync-config.tf here), which no
# function holds, and the key that can only stop a feature flag (FLAGS_STOP_SECRET: dolphin-labs #11391) from
# dolphin-flags-stop/sports/production in THIS account (dolphin-flags-stop.tf here, never copied into the Dolphin account).
# Load just those bindings after the site deploys; Wrangler keeps all other bindings.
#
# lights-mcp (Worker lights-mcp-prod, lights-mcp-prod.tf) is Terraform's alone: workers-prod/lights-mcp/terraform and nothing
# out of band. The load refuses it without every name the Worker's sign-in and site need, and with any other.
#
# Production values only ever go to `<SITE>-prod`; staging has its own containers and loader (workers-stage-secrets.sh).
set -euo pipefail
{ set +x; } 2>/dev/null

SITE=${1:?usage: workers-prod-secrets.sh SITE}
[[ "$SITE" =~ ^[a-z][a-z0-9-]*$ ]] || { echo "not a site name: $SITE" >&2; exit 2; }
WORKER="$SITE-prod"
ACCOUNT_ID=12ea67fb7ced068de03f35c22688e436

DOLPHIN_ACCOUNT_ID=484888470752
SOURCE_ACCOUNT=""   # empty: this account
MANAGED_CONTAINER=1 # workers-prod/SITE/terraform exists (Terraform writes it)

# Exactly what each site's out-of-band container must hold (colton-games: workers-prod-secrets.tf,
# local.colton_games_prod_worker_out_of_band; dolphin-maps: the names its Worker reads, ejc3/aws #529), so a missing
# credential is refused here and not found after the cutover.
case "$SITE" in
  colton-games) OUT_OF_BAND_NAMES="SKYHOOK_LEADERBOARD_SECRET SUPABASE_SECRET_KEY SUPABASE_URL" ;;
  dolphin-labs)
    SOURCE_ACCOUNT=$DOLPHIN_ACCOUNT_ID
    MANAGED_CONTAINER=""
    OUT_OF_BAND_NAMES="BROWSERBASE_API_KEY FLAGS_STOP_SECRET SCRAPINGDOG_API_KEY SYNC_CONFIG_SECRET SYNC_TOUCH_SECRET THERUNDOWN_API_KEY"
    ;;
  dolphin-maps)
    SOURCE_ACCOUNT=$DOLPHIN_ACCOUNT_ID
    MANAGED_CONTAINER=1 # workers-prod/dolphin-maps/terraform: the moderation key (dolphin-maps-moderation.tf)
    OUT_OF_BAND_NAMES="ACCOUNT_TOKEN_KEY APPLE_BUNDLE_ID APPLE_KEY_ID APPLE_PRIVATE_KEY APPLE_SERVICES_ID APPLE_TEAM_ID"
    OUT_OF_BAND_NAMES+=" GOOGLE_CLIENT_ID GOOGLE_CLIENT_SECRET LEDGER_AUTH_TOKEN LEDGER_DATABASE_URL TURSO_AUTH_TOKEN TURSO_DATABASE_URL"
    # The arrival page's place lookups (dolphin-maps /api/place, server-side only): the fetch services Dolphin licenses.
    OUT_OF_BAND_NAMES+=" BROWSERBASE_API_KEY BROWSERBASE_PROJECT_ID EXA_API_KEY SCRAPINGDOG_API_KEY"
    # The trivia queue's bearer token (dolphin-maps#2050, ejc3/aws#1054): random, its own value per environment.
    OUT_OF_BAND_NAMES+=" TRIVIA_QUEUE_TOKEN"
    ;;
  lights)
    # lights-prod.tf: workers-prod/lights/terraform, and the stock's hosted browser, the two names Lights uses from the
    # shared browserbase/credentials in this account (as workers-stage-secrets.sh lights does for staging).
    OUT_OF_BAND_NAMES="BROWSERBASE_API_KEY BROWSERBASE_PROJECT_ID"
    ;;
  lights-mcp) OUT_OF_BAND_NAMES="" ;; # every value is Terraform's
  *) echo "no production Worker secrets are defined for $SITE (workers-prod-secrets.tf)" >&2; exit 2 ;;
esac

# Which one site holds the 17TRACK key: scripts/lights-tracking-site.txt, `staging` or `production` (README, "Lights package
# tracking"). 17TRACK has one webhook, so with the key on both sites one site's deletion would delete the other's parcels.
TRACKING_SITE=""
if [[ "$SITE" == lights ]]; then
  TRACKING_SITE=$(cat "$(dirname "${BASH_SOURCE[0]}")/lights-tracking-site.txt") || TRACKING_SITE=""
  case "$TRACKING_SITE" in
    staging | production) ;;
    *) echo "scripts/lights-tracking-site.txt must say exactly staging or production: nothing loaded" >&2; exit 2 ;;
  esac
fi

read_container() {
  if [[ -z "$SOURCE_ACCOUNT" ]]; then
    aws secretsmanager get-secret-value --region us-west-1 --secret-id "$1" --query SecretString --output text 2>/dev/null \
      || { echo "$1 has no value yet: put one first (see workers-prod-secrets.tf)" >&2; return 1; }
    return
  fi
  # A one-hour session in the Dolphin account, held only in a subshell's environment (never on a command line or on
  # disk), used for this one read. It fails closed: with no complete session there is no read at all, because the
  # caller's own credentials would read this account, which does not hold the container.
  local key secret token
  read -r key secret token < <(aws sts assume-role --role-arn "arn:aws:iam::$SOURCE_ACCOUNT:role/OrganizationAccountAccessRole" \
    --role-session-name "workers-prod-secrets-$(id -un)" \
    --query 'Credentials.[AccessKeyId,SecretAccessKey,SessionToken]' --output text 2>/dev/null) || true
  if [[ -z "${key:-}" || -z "${secret:-}" || -z "${token:-}" || "$key" == None || "$token" == None ]]; then
    echo "no session in account $SOURCE_ACCOUNT (assume-role of OrganizationAccountAccessRole failed)" >&2
    return 1
  fi
  (
    export AWS_ACCESS_KEY_ID="$key" AWS_SECRET_ACCESS_KEY="$secret" AWS_SESSION_TOKEN="$token"
    # Either profile variable makes the CLI ignore the session in the environment.
    unset AWS_PROFILE AWS_DEFAULT_PROFILE
    aws secretsmanager get-secret-value --region us-west-1 --secret-id "$1" --query SecretString --output text 2>/dev/null
  ) || { echo "$1 in account $SOURCE_ACCOUNT has no value yet: put one first (dolphin-labs-hq/dolphin-aws, secrets.tf; a /terraform container is written by an apply here)" >&2; return 1; }
}
if [[ "$SITE" == dolphin-labs ]]; then
  # Each source can hold fields for other consumers. Only these six string values belong to the site: the two
  # scorebook fetch keys, TheRundown's, which its lines are read with (the site's RUNDOWN_ODDS var, wrangler.jsonc),
  # the sync's writers' bearer, which the touch route checks, the key of its switches, which the config route checks, and
  # the key that can only stop a feature flag.
  scrapingdog=$(read_container "scrapingdog/api-key") || exit 1
  browserbase=$(read_container "browserbase/credentials") || exit 1
  therundown=$(read_container "therundown/api-key") || exit 1
  synctouch=$(read_container "dolphin-labs/sync-touch") || exit 1
  syncconfig=$(read_container "dolphin-labs/sync-config") || exit 1
  # Read from THIS (management) account with the caller's own credentials, never from the Dolphin account.
  flagsstop=$(aws secretsmanager get-secret-value --region us-west-1 --secret-id dolphin-flags-stop/sports/production \
    --query SecretString --output text) || {
    echo "could not read dolphin-flags-stop/sports/production in this account (dolphin-flags-stop.tf)" >&2
    exit 1
  }
  OUT_OF_BAND=$(SCRAPINGDOG="$scrapingdog" BROWSERBASE="$browserbase" THERUNDOWN="$therundown" SYNCTOUCH="$synctouch" SYNCCONFIG="$syncconfig" FLAGSSTOP="$flagsstop" python3 -c '
import json, os, sys
try:
    out = {key + "_API_KEY": json.loads(os.environ[key])[key + "_API_KEY"]
           for key in ("SCRAPINGDOG", "BROWSERBASE", "THERUNDOWN")}
    out["SYNC_TOUCH_SECRET"] = json.loads(os.environ["SYNCTOUCH"])["SYNC_TOUCH_SECRET"]
    out["SYNC_CONFIG_SECRET"] = json.loads(os.environ["SYNCCONFIG"])["SYNC_CONFIG_SECRET"]
    out["FLAGS_STOP_SECRET"] = json.loads(os.environ["FLAGSSTOP"])["FLAGS_STOP_SECRET"]
    print(json.dumps(out))
except (ValueError, TypeError, KeyError):
    sys.exit("missing or invalid Dolphin site credential (scrapingdog, browserbase, therundown, sync-touch, sync-config or flags-stop)")
') || exit 1
  unset scrapingdog browserbase therundown synctouch syncconfig flagsstop
elif [[ "$SITE" == lights ]]; then
  # The shared credential may hold fields for other consumers: only the two Lights uses, values off the command line.
  browserbase=$(read_container "browserbase/credentials") || exit 1
  OUT_OF_BAND=$(BROWSERBASE="$browserbase" python3 -c '
import json, os, sys
try:
    source = json.loads(os.environ["BROWSERBASE"])
    print(json.dumps({k: source[k] for k in ("BROWSERBASE_API_KEY", "BROWSERBASE_PROJECT_ID")}))
except (ValueError, TypeError, KeyError):
    sys.exit("browserbase/credentials must contain BROWSERBASE_API_KEY and BROWSERBASE_PROJECT_ID")
') || exit 1
  unset browserbase
elif [[ -z "$OUT_OF_BAND_NAMES" ]]; then
  OUT_OF_BAND="" # none is defined, so none is read
else
  OUT_OF_BAND=$(read_container "workers-prod/$SITE") || exit 1
fi
MANAGED=""
if [[ -n "$MANAGED_CONTAINER" ]]; then
  MANAGED=$(read_container "workers-prod/$SITE/terraform") || exit 1
fi

# Apple Music's developer-token key (dolphin-maps-musickit.tf): in THIS account, read with the caller's own credentials (not
# the Dolphin session), and merged as a third container. With no value yet (or no container yet) the site is loaded
# without it, and keeps Apple Music off on the car screen; any other failure refuses the whole load.
MUSICKIT=""
if [[ "$SITE" == dolphin-maps ]]; then
  MKERR=$(mktemp)
  if ! MUSICKIT=$(aws secretsmanager get-secret-value --region us-west-1 --secret-id dolphin-maps/musickit --query SecretString --output text 2>"$MKERR"); then
    MUSICKIT=""
    if grep -q ResourceNotFoundException "$MKERR"; then
      echo "dolphin-maps/musickit has no value yet: loading without Apple Music's key (dolphin-maps-musickit.tf)" >&2
    else
      echo "could not read dolphin-maps/musickit in this account:" >&2
      sed 's/^/  /' "$MKERR" >&2
      rm -f "$MKERR"
      exit 1
    fi
  fi
  rm -f "$MKERR"
fi

# The 17TRACK key (lights/tracking-api-key): a plain string in THIS account, read with the caller's own credentials. With no
# value yet the site is loaded without it (the Worker reports tracking off); any other failure refuses the whole load.
TRACKING=""
if [[ "$SITE" == lights && "$TRACKING_SITE" != production ]]; then
  echo "tracking is staging's (scripts/lights-tracking-site.txt): if $WORKER's /api/health still says tracking is on, run: wrangler secret delete LIGHTS_TRACKING_API_KEY --name $WORKER" >&2
elif [[ "$SITE" == lights ]]; then
  TKERR=$(mktemp)
  if ! TRACKING=$(aws secretsmanager get-secret-value --region us-west-1 --secret-id lights/tracking-api-key --query SecretString --output text 2>"$TKERR"); then
    TRACKING=""
    if grep -q ResourceNotFoundException "$TKERR"; then
      echo "lights/tracking-api-key has no value yet: loading without the tracking key (tracking stays off)" >&2
    else
      echo "could not read lights/tracking-api-key in this account:" >&2
      sed 's/^/  /' "$TKERR" >&2
      rm -f "$TKERR"
      exit 1
    fi
  fi
  rm -f "$TKERR"
fi

# Lights' and dolphin-maps' Apple keys (lights-apple-key.tf, dolphin-maps-apple-key.tf): in THIS account, read with the
# caller's own credentials, and made into the Worker's four APNS_ names by scripts/lights-apple-key.py. With no value yet the
# site is loaded without it (messages stay off); any other failure refuses the whole load.
APPLE_KEY=""
if [[ "$SITE" == lights || "$SITE" == dolphin-maps ]]; then
  AKERR=$(mktemp)
  if ! APPLE_KEY=$(aws secretsmanager get-secret-value --region us-west-1 --secret-id "$SITE/apple-key" --query SecretString --output text 2>"$AKERR"); then
    APPLE_KEY=""
    if grep -q ResourceNotFoundException "$AKERR"; then
      echo "$SITE/apple-key has no value yet: loading without Apple's key (messages to phones stay off)" >&2
    else
      echo "could not read $SITE/apple-key in this account:" >&2
      sed 's/^/  /' "$AKERR" >&2
      rm -f "$AKERR"
      exit 1
    fi
  fi
  rm -f "$AKERR"
  if [[ -n "$APPLE_KEY" ]]; then
    APPLE_KEY=$(APPLE_KEY_JSON="$APPLE_KEY" MANAGED="$MANAGED" python3 "$(dirname "${BASH_SOURCE[0]}")/lights-apple-key.py" "$SITE") || exit 1
  fi
fi

# Whose an old sign-in is (lights-owners.tf): the key in Terraform's container must be the one in the second copy, lights/prod/owners.
if [[ "$SITE" == lights ]]; then
  MANAGED="$MANAGED" python3 "$(dirname "${BASH_SOURCE[0]}")/lights-owners.py" loaded prod || exit 1
fi

# Merge and check in one place; the merged object goes to stdout, names and refusals to stderr.
JSON=$(OUT_OF_BAND="$OUT_OF_BAND" MANAGED="$MANAGED" MUSICKIT="$MUSICKIT" TRACKING="$TRACKING" APPLE_KEY="$APPLE_KEY" MANAGED_CONTAINER="$MANAGED_CONTAINER" OUT_OF_BAND_NAMES="$OUT_OF_BAND_NAMES" python3 -c '
import json, os, re, sys
merged = {}
for label in ("OUT_OF_BAND", "MANAGED"):
    if label == "MANAGED" and not os.environ["MANAGED_CONTAINER"]:
        continue
    if label == "OUT_OF_BAND" and not os.environ["OUT_OF_BAND_NAMES"]:
        continue
    try:
        d = json.loads(os.environ[label])
    except ValueError:
        sys.exit("%s: not JSON" % label.lower())
    if not isinstance(d, dict) or not d:
        sys.exit("%s: empty or not an object" % label.lower())
    for k, v in d.items():
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", k):
            sys.exit("bad variable name: %s" % k)
        if not isinstance(v, str) or not v.strip():
            sys.exit("empty value for %s" % k)
        if re.fullmatch(r"\[[A-Za-z _]{4,14}\]", v):
            sys.exit("%s is a placeholder, not a value" % k)
        if k in merged:
            sys.exit("%s is in both containers: each name has one owner (workers-prod-secrets.tf)" % k)
        merged[k] = v
    if label == "OUT_OF_BAND" and sorted(d) != sorted(os.environ["OUT_OF_BAND_NAMES"].split()):
        sys.exit("workers-prod/%s must hold exactly: %s (it holds: %s)" % (sys.argv[1], os.environ["OUT_OF_BAND_NAMES"], " ".join(sorted(d))))
required = set()
if sys.argv[1] == "dolphin-maps":
    required = {"MODERATION_AWS_ACCESS_KEY_ID", "MODERATION_AWS_SECRET_ACCESS_KEY",
                "MODERATION_AWS_REGION", "MODERATION_TEXT_REGION"}
elif sys.argv[1] == "lights":
    # Production Lights skips Access on its bypassed paths (lights-prod.tf, step 3) and trusts the Access token on the
    # rest only once it can verify it, which needs the team and the audience of the host application. ACCESS_AUD joins
    # the container at step 2, so the loader runs then, and never loads a Worker that cannot check the token.
    required = {"ACCESS_TEAM_DOMAIN", "ACCESS_AUD"}
elif sys.argv[1] == "lights-mcp":
    # Every name is written by Terraform (lights-mcp-prod.tf). Without LIGHTS_SITE the Worker answers 503.
    required = {"ACCESS_CLIENT_ID", "ACCESS_CLIENT_SECRET", "ACCESS_AUTHORIZATION_URL", "ACCESS_TOKEN_URL",
                "ACCESS_JWKS_URL", "ACCESS_ISSUER", "LIGHTS_SITE", "LIGHTS_SERVICE_SECRET"}
    if set(merged) - required:
        sys.exit("workers-prod/lights-mcp/terraform holds names the Worker does not read: " + ", ".join(sorted(set(merged) - required)))
if required:
    missing = required.difference(json.loads(os.environ["MANAGED"] or "{}"))
    if missing:
        sys.exit("managed container is missing required names: " + ", ".join(sorted(missing)))
if sys.argv[1] == "lights":
    # Refused on either site: from a container it would reach the site that does not hold tracking.
    if "LIGHTS_TRACKING_API_KEY" in merged:
        sys.exit("LIGHTS_TRACKING_API_KEY is in a container: each name has one owner (lights/tracking-api-key)")
    tracking = os.environ.get("TRACKING", "").strip()
    if tracking:
        merged["LIGHTS_TRACKING_API_KEY"] = tracking
for k, v in json.loads(os.environ.get("APPLE_KEY") or "{}").items():
    if k in merged:
        sys.exit("%s is in two containers: each name has one owner (SITE/apple-key)" % k)
    merged[k] = v
musickit = os.environ.get("MUSICKIT", "")
if musickit:
    try:
        d = json.loads(musickit)
    except ValueError:
        sys.exit("dolphin-maps/musickit: not JSON")
    names = {"MUSICKIT_KEY_ID", "MUSICKIT_TEAM_ID", "MUSICKIT_PRIVATE_KEY"}
    if not isinstance(d, dict) or set(d) != names:
        sys.exit("dolphin-maps/musickit must hold exactly: " + " ".join(sorted(names)))
    for k, v in d.items():
        if not isinstance(v, str) or not v.strip():
            sys.exit("empty value for %s" % k)
        if re.fullmatch(r"\[[A-Za-z _]{4,14}\]", v):
            sys.exit("%s is a placeholder, not a value" % k)
        if k in merged:
            sys.exit("%s is in both containers: each name has one owner (dolphin-maps-musickit.tf)" % k)
        merged[k] = v
    if not re.fullmatch(r"[A-Z0-9]{10}", d["MUSICKIT_KEY_ID"]) or not re.fullmatch(r"[A-Z0-9]{10}", d["MUSICKIT_TEAM_ID"]):
        sys.exit("dolphin-maps/musickit: MUSICKIT_KEY_ID and MUSICKIT_TEAM_ID are 10-character Apple ids")
    if "-----BEGIN PRIVATE KEY-----" not in d["MUSICKIT_PRIVATE_KEY"]:
        sys.exit("dolphin-maps/musickit: MUSICKIT_PRIVATE_KEY is not the PEM text of the .p8")
source = {"dolphin-labs": "Dolphin news", "lights": "browserbase/credentials and workers-prod/lights/terraform",
          "lights-mcp": "workers-prod/lights-mcp/terraform"}.get(sys.argv[1], "workers-prod/" + sys.argv[1])
print("%s: loading %d names into %s: %s" % (source, len(merged), sys.argv[2], ", ".join(sorted(merged))), file=sys.stderr)
sys.stdout.write(json.dumps(merged))
' "$SITE" "$WORKER")
unset OUT_OF_BAND MANAGED MUSICKIT APPLE_KEY TRACKING

export CLOUDFLARE_ACCOUNT_ID=$ACCOUNT_ID
CLOUDFLARE_API_TOKEN=$(aws secretsmanager get-secret-value --region us-west-1 --secret-id cloudflare-workers-deploy-token --query SecretString --output text | tr -d '\n')
export CLOUDFLARE_API_TOKEN
printf '%s' "$JSON" | (cd /tmp && npx --yes wrangler@4.147.0 secret bulk --name "$WORKER" 2>&1 | grep -E "Successfully|Error|✘" | sed 's/^/  wrangler: /')
unset JSON CLOUDFLARE_API_TOKEN
