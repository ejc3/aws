#!/bin/bash
# Load a staging Worker's runtime secrets from AWS into Cloudflare.
#
#   scripts/workers-stage-secrets.sh SITE          e.g. imagine -> reads workers-stage/imagine, loads Worker imagine-stage
#
# Source of truth: the Secrets Manager container workers-stage/SITE (JSON of variable name -> value; see
# workers-stage-secrets.tf). Dolphin's sites (dolphin-labs, dolphin-films, dolphin-maps, lights-accounts) keep theirs in the Dolphin account
# (dolphin-labs-hq/dolphin-aws, secrets.tf), read through OrganizationAccountAccessRole from this account's
# administration; every other site's container is in this account. A site whose Worker also gets values Terraform makes
# (dolphin-maps: the moderation key, dolphin-maps-moderation.tf; dolphin-labs: FANTASY_ACCESS_AUD, the Access audience of
# its hostname, dolphin-labs-stage-fantasy.tf, and SYNC_CONFIG_SECRET, the key of its sync's switches,
# dolphin-sync-config.tf) has a second container, workers-stage/SITE/terraform, beside it. dolphin-labs also reads
# FLAGS_STOP_SECRET (dolphin-flags-stop.tf) directly from dolphin-flags-stop/sports/staging in this account. Lights reads
# its Bedrock settings from that managed container and its two inventory bindings from the shared
# browserbase/credentials in this account. A name in both refuses the whole load. The result is piped to `wrangler secret bulk`, so no
# value is on a command line, in a file or in this script's output; only names are printed. Run it AFTER the site's own
# deploy has finished: a secret change made while a deploy is uploading can be lost when that deploy activates.
# dolphin-maps also gets dolphin-maps/musickit (Apple Music's developer-token key, dolphin-maps-musickit.tf), kept in THIS
# account and read with the caller's own credentials; while it has no value the load goes on without it.
# lights gets the key with which the site signs its own questions to its accounts service, DOLPHIN_ACCOUNTS_KEY, from Terraform's container
# (lights-accounts-stage.tf).
# lights and dolphin-maps also get SITE/apple-key as the four APNS_ names (lights-apple-key.tf, dolphin-maps-apple-key.tf).
# costume-accounts also gets the private key of costume/apple-key (costume-apple-key.tf) as APPLE_SIGN_IN_KEY, read the same way.
# lights also gets lights/tracking-api-key (the 17TRACK key, a plain string the owner stored; Terraform never holds it) as
# LIGHTS_TRACKING_API_KEY, read the same way, but only while scripts/lights-tracking-site.txt says staging; while it has no
# value the load goes on without it and tracking stays off.
# family-identity (Worker family-identity-stage) holds the federation signing key and, once each is wanted, the keys that app
# tokens and the copies of Family's keys are signed with, the checks' accounts and the two shown addresses; the load refuses any
# other name.
# costume-accounts (Worker costume-accounts-stage) holds two: its own federation signing key and its own app-token key. It may hold
# the secret of its own Google web client, the two of signing in inside its app, the one shown address (REVIEW_ADDRESS), its test people's
# (TEST_ADDRESSES) and the owner's (PERSON_ADDRESS).
# family (Worker family-stage) gets its Access token for the directory from Terraform's container (family-directory-site.tf). The one key that
# scripts/family-visitor-key.sh makes is loaded only when that script calls this (FAMILY_VISITOR_KEY_TOO), since the API has to know it first.
# family-mcp (Worker family-mcp-stage) is Terraform's alone (family-mcp-stage.tf): the load refuses it without every name the
# Worker's sign-in and Family tools need. lights-mcp (Worker lights-mcp-stage, lights-mcp-stage.tf) is the same.
# lights-accounts (Worker lights-accounts-stage, lights-accounts-stage.tf) holds two: its own federation signing key and its own app-token key. It
# may hold the checks' two people, two shown addresses and its test people's, all of staging alone. To the last this adds the made-up people of
# lights-test-people.tf, read from workers-stage-agents/lights-test-people in this account. It also gets the private key of
# lights/apple-key as APPLE_SIGN_IN_KEY, read as above. It is the one site to load BEFORE its first deploy, which makes the Worker, empty.
set -euo pipefail
{ set +x; } 2>/dev/null

SITE=${1:?usage: workers-stage-secrets.sh SITE}
[[ "$SITE" =~ ^[a-z][a-z0-9-]*$ ]] || { echo "not a site name: $SITE" >&2; exit 2; }
WORKER="$SITE-stage"
ACCOUNT_ID=12ea67fb7ced068de03f35c22688e436

DOLPHIN_ACCOUNT_ID=484888470752
MANAGED_CONTAINER="" # set: workers-stage/SITE/terraform exists too (Terraform writes it)
case "$SITE" in
  dolphin-films | lights-accounts) SOURCE_ACCOUNT=$DOLPHIN_ACCOUNT_ID ;;
  dolphin-labs | dolphin-maps) SOURCE_ACCOUNT=$DOLPHIN_ACCOUNT_ID MANAGED_CONTAINER=1 ;;
  family | lights) SOURCE_ACCOUNT="" MANAGED_CONTAINER=1 ;;
  *) SOURCE_ACCOUNT="" ;;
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
    aws secretsmanager get-secret-value --region us-west-1 --secret-id "$1" --query SecretString --output text
    return
  fi
  # A one-hour session in the Dolphin account, held only in a subshell's environment (never on a command line or on
  # disk), used for this one read. It fails closed: with no complete session there is no read at all, because the
  # caller's own credentials would read this account's copy, which is not the source any more.
  local key secret token
  read -r key secret token < <(aws sts assume-role --role-arn "arn:aws:iam::$SOURCE_ACCOUNT:role/OrganizationAccountAccessRole" \
    --role-session-name "workers-stage-secrets-$(id -un)" \
    --query 'Credentials.[AccessKeyId,SecretAccessKey,SessionToken]' --output text) || true
  if [[ -z "${key:-}" || -z "${secret:-}" || -z "${token:-}" || "$key" == None || "$token" == None ]]; then
    echo "no session in account $SOURCE_ACCOUNT (assume-role of OrganizationAccountAccessRole failed)" >&2
    return 1
  fi
  (
    export AWS_ACCESS_KEY_ID="$key" AWS_SECRET_ACCESS_KEY="$secret" AWS_SESSION_TOKEN="$token"
    # Either profile variable makes the CLI ignore the session in the environment.
    unset AWS_PROFILE AWS_DEFAULT_PROFILE
    exec aws secretsmanager get-secret-value --region us-west-1 --secret-id "$1" --query SecretString --output text
  )
}

# AWS's error text names the cause (AccessDenied, ExpiredToken, ResourceNotFound) and carries no secret; show it.
ERR=$(mktemp)
trap 'rm -f "$ERR"' EXIT
read_or_say() {
  if ! read_container "$1" 2>"$ERR"; then
    echo "could not read $1 in account ${SOURCE_ACCOUNT:-this one}; if it has no value yet, put one first (see workers-stage-secrets.tf; a /terraform container is written by an apply here):" >&2
    sed 's/^/  /' "$ERR" >&2
    return 1
  fi
}
if [[ "$SITE" == lights ]]; then
  # The shared credential may hold fields for other consumers. Select the two Lights uses
  # before the common validation and collision checks, and keep their values off the command line.
  OUT_OF_BAND=$(read_or_say browserbase/credentials | python3 -c '
import json, sys
try:
    source = json.load(sys.stdin)
    print(json.dumps({k: source[k] for k in ("BROWSERBASE_API_KEY", "BROWSERBASE_PROJECT_ID")}))
except (ValueError, TypeError, KeyError):
    sys.exit("browserbase/credentials must contain BROWSERBASE_API_KEY and BROWSERBASE_PROJECT_ID")
') || exit 1
elif [[ "$SITE" == family && "${FAMILY_VISITOR_KEY_TOO:-}" != 1 ]]; then
  OUT_OF_BAND=""
  echo "the visitor key, if there is one, stays as it is: scripts/family-visitor-key.sh gives it, after the API has it" >&2
else
  OUT_OF_BAND=$(read_or_say "workers-stage/$SITE") || exit 1
fi
MANAGED=""
if [[ -n "$MANAGED_CONTAINER" ]]; then
  MANAGED=$(read_or_say "workers-stage/$SITE/terraform") || exit 1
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
if [[ "$SITE" == lights && "$TRACKING_SITE" != staging ]]; then
  echo "tracking is production's (scripts/lights-tracking-site.txt): if $WORKER's /api/health still says tracking is on, run: wrangler secret delete LIGHTS_TRACKING_API_KEY --name $WORKER" >&2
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
# site is loaded without it (messages stay off); any other failure refuses the whole load. lights-accounts gets Lights' too, as the one name
# APPLE_SIGN_IN_KEY: it revokes Sign in with Apple when an account is deleted, once dolphin-labs' settings name the key's id and the team's.
# costume-accounts gets Costume Party's own (costume-apple-key.tf) under that name too.
APPLE_KEY=""
APPLE_KEY_OF=$SITE WITHOUT_APPLE="messages to phones stay off"
if [[ "$SITE" == lights-accounts || "$SITE" == costume-accounts ]]; then
  APPLE_KEY_OF=${SITE%-accounts} WITHOUT_APPLE="Sign in with Apple is not revoked when an account is deleted"
fi
if [[ "$SITE" == lights || "$SITE" == lights-accounts || "$SITE" == costume-accounts || "$SITE" == dolphin-maps ]]; then
  AKERR=$(mktemp)
  if ! APPLE_KEY=$(aws secretsmanager get-secret-value --region us-west-1 --secret-id "$APPLE_KEY_OF/apple-key" --query SecretString --output text 2>"$AKERR"); then
    APPLE_KEY=""
    if grep -q ResourceNotFoundException "$AKERR"; then
      echo "$APPLE_KEY_OF/apple-key has no value yet: loading without Apple's key ($WITHOUT_APPLE)" >&2
    else
      echo "could not read $APPLE_KEY_OF/apple-key in this account:" >&2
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

# The made-up people of Lights' test site (lights-test-people.tf): in THIS account, read with the caller's own credentials. They are let in at
# Lights' accounts on staging and their codes are mailed. Switched off there is no such secret, and the site is loaded without them; any other
# failure refuses the whole load.
TEST_PEOPLE=""
if [[ "$SITE" == lights-accounts ]]; then
  TPERR=$(mktemp)
  if ! TEST_PEOPLE=$(aws secretsmanager get-secret-value --region us-west-1 --secret-id workers-stage-agents/lights-test-people --query SecretString --output text 2>"$TPERR"); then
    TEST_PEOPLE=""
    if grep -q ResourceNotFoundException "$TPERR"; then
      echo "there are no made-up people of Lights' test site: loading without them (lights-test-people.tf)" >&2
    else
      echo "could not read workers-stage-agents/lights-test-people in this account:" >&2
      sed 's/^/  /' "$TPERR" >&2
      rm -f "$TPERR"
      exit 1
    fi
  fi
  rm -f "$TPERR"
fi

# Whose an old sign-in is (lights-owners.tf): the key in Terraform's container must be the one in the second copy, lights/stage/owners.
if [[ "$SITE" == lights ]]; then
  MANAGED="$MANAGED" python3 "$(dirname "${BASH_SOURCE[0]}")/lights-owners.py" loaded stage || exit 1
fi

# The key that can only stop a Dolphin Sports feature flag (dolphin-flags-stop.tf): kept strictly in THIS account,
# read with the caller's own credentials (never from the Dolphin account).
FLAGS_STOP=""
if [[ "$SITE" == dolphin-labs ]]; then
  FLAGS_STOP=$(aws secretsmanager get-secret-value --region us-west-1 --secret-id dolphin-flags-stop/sports/staging \
    --query SecretString --output text) || {
    echo "could not read dolphin-flags-stop/sports/staging in this account (dolphin-flags-stop.tf)" >&2
    exit 1
  }
fi

# Refuse anything that is not a plain {NAME: non-empty string} object, or that is Vercel's placeholder for a hidden value,
# and a name in both containers; the merged object goes to stdout, names and refusals to stderr.
JSON=$(OUT_OF_BAND="$OUT_OF_BAND" MANAGED="$MANAGED" MUSICKIT="$MUSICKIT" TRACKING="$TRACKING" APPLE_KEY="$APPLE_KEY" FLAGS_STOP="$FLAGS_STOP" TEST_PEOPLE="$TEST_PEOPLE" python3 -c '
import json, os, re, sys
merged = {}
for label in ("OUT_OF_BAND", "MANAGED"):
    if not os.environ[label] and (label == "MANAGED" or sys.argv[1] == "family"):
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
            sys.exit("%s is in both containers: each name has one owner (workers-stage-secrets.tf)" % k)
        merged[k] = v
if sys.argv[1] == "dolphin-maps":
    required = {"MODERATION_AWS_ACCESS_KEY_ID", "MODERATION_AWS_SECRET_ACCESS_KEY",
                "MODERATION_AWS_REGION", "MODERATION_TEXT_REGION"}
    missing = required.difference(json.loads(os.environ["MANAGED"] or "{}"))
    if missing:
        sys.exit("managed container is missing required names: " + ", ".join(sorted(missing)))
if sys.argv[1] == "dolphin-labs":
    required = {"FANTASY_ACCESS_AUD", "SYNC_CONFIG_SECRET"}
    missing = required.difference(json.loads(os.environ["MANAGED"] or "{}"))
    if missing:
        sys.exit("managed container is missing required names: " + ", ".join(sorted(missing)))
    try:
        fs = json.loads(os.environ.get("FLAGS_STOP") or "")
    except ValueError:
        sys.exit("dolphin-flags-stop/sports/staging: not JSON")
    if not isinstance(fs, dict) or set(fs) != {"FLAGS_STOP_SECRET"}:
        sys.exit("dolphin-flags-stop/sports/staging must hold exactly FLAGS_STOP_SECRET")
    val = fs["FLAGS_STOP_SECRET"]
    if not isinstance(val, str) or not val.strip():
        sys.exit("empty value for FLAGS_STOP_SECRET")
    if re.fullmatch(r"\[[A-Za-z _]{4,14}\]", val):
        sys.exit("FLAGS_STOP_SECRET is a placeholder, not a value")
    if "FLAGS_STOP_SECRET" in merged:
        sys.exit("FLAGS_STOP_SECRET is in both containers: each name has one owner (dolphin-flags-stop.tf)")
    merged["FLAGS_STOP_SECRET"] = val
if sys.argv[1] == "lights":
    required = {"LIGHTS_AWS_ACCESS_KEY_ID", "LIGHTS_AWS_SECRET_ACCESS_KEY", "LIGHTS_BEDROCK_REGION", "LIGHTS_BEDROCK_MODEL", "LIGHTS_ADMIN_SECRET", "APPLE_BUNDLE_ID",
                "LIGHTS_CLAIMS_BUCKET", "LIGHTS_OWNERS_KEY", "DOLPHIN_ACCOUNTS_KEY"}
    missing = required.difference(json.loads(os.environ["MANAGED"] or "{}"))
    if missing:
        sys.exit("managed container is missing required names: " + ", ".join(sorted(missing)))
    # Its name says whose it is: not the key that the accounts service signs app tokens with, and not one of production.
    if not re.fullmatch(r"lights-stage-site-[0-9]{4}-[0-9]{2}-[0-9]{2}:[0-9a-f]{64}", merged["DOLPHIN_ACCOUNTS_KEY"]):
        sys.exit("DOLPHIN_ACCOUNTS_KEY is not the own key of the staging site of Lights (lights-accounts-stage.tf makes it)")
if sys.argv[1] == "family-mcp":
    # Every name is written by Terraform (family-mcp-stage.tf). FAMILY_SITE_URL is a var in the wrangler.jsonc of the
    # Worker: a secret of the same name would collide with it.
    required = {"ACCESS_CLIENT_ID", "ACCESS_CLIENT_SECRET", "ACCESS_AUTHORIZATION_URL", "ACCESS_TOKEN_URL",
                "ACCESS_JWKS_URL", "ACCESS_ISSUER", "ORBIT_API", "FAMILY_SERVICE_SECRET"}
    missing = required.difference(merged)
    if missing:
        sys.exit("workers-stage/family-mcp is missing required names: " + ", ".join(sorted(missing)))
    if "FAMILY_SITE_URL" in merged:
        sys.exit("FAMILY_SITE_URL is a var in the wrangler.jsonc of family-mcp-stage, not a secret")
if sys.argv[1] == "lights-mcp":
    # Every name is written by Terraform (lights-mcp-stage.tf). Without LIGHTS_SITE the Worker answers 503.
    required = {"ACCESS_CLIENT_ID", "ACCESS_CLIENT_SECRET", "ACCESS_AUTHORIZATION_URL", "ACCESS_TOKEN_URL",
                "ACCESS_JWKS_URL", "ACCESS_ISSUER", "LIGHTS_SITE", "LIGHTS_SERVICE_SECRET", "APPLE_SERVICES_ID"}
    missing = required.difference(merged)
    if missing:
        sys.exit("workers-stage/lights-mcp is missing required names: " + ", ".join(sorted(missing)))
    # Only for tests of the Worker: it stands somebody else in for Apple.
    if "APPLE_TEST_ISSUER" in merged:
        sys.exit("workers-stage/lights-mcp must not hold APPLE_TEST_ISSUER")
    # The sign-in by a Dolphin account: both or neither (lights-accounts-stage.tf). With one of them the Worker would go on with Access.
    account = {name: merged[name] for name in ("LIGHTS_ACCOUNTS_ISSUER", "LIGHTS_ACCOUNTS_KEY") if name in merged}
    if account and not (
        re.fullmatch(r"https://[a-z0-9.-]+", account.get("LIGHTS_ACCOUNTS_ISSUER", ""))
        and re.fullmatch(r"lights-stage-agents-[0-9]{4}-[0-9]{2}-[0-9]{2}:-----BEGIN PRIVATE KEY-----\n[A-Za-z0-9+/=\n]+-----END PRIVATE KEY-----\n?", account.get("LIGHTS_ACCOUNTS_KEY", ""))
    ):
        sys.exit("workers-stage/lights-mcp does not hold both of LIGHTS_ACCOUNTS_ISSUER and LIGHTS_ACCOUNTS_KEY as Terraform makes them")
def _p256_keys(raw, kid_pat):
    items = json.loads(raw)
    if not isinstance(items, list) or not items:
        return None
    kids = set()
    for k in items:
        if not isinstance(k, dict):
            return None
        kid, jwk = k.get("kid"), k.get("jwk")
        if not isinstance(kid, str) or not re.fullmatch(kid_pat, kid) or kid in kids:
            return None
        if not isinstance(jwk, dict) or jwk.get("kty") != "EC" or jwk.get("crv") != "P-256":
            return None
        if not all(isinstance(jwk.get(f), str) and jwk[f].strip() for f in ("x", "y", "d")):
            return None
        kids.add(kid)
    return items
if sys.argv[1] == "lights-accounts":
    # Its two keys, what else staging may hold if it is there, and nothing else (lights-accounts-stage.tf): the deploy of the service refuses any
    # other name. One made for the accounts of Family or Costume Party is refused: its name says whose it is. The key of Apple comes from
    # lights/apple-key, below, and has no place in the container.
    ours = r"lights-stage-[0-9]{4}-[0-9]{2}-[0-9]{2}"
    check = r"lights-stage-%s-[a-z0-9]{32}@family-smoke\.invalid [2-9A-HJKMNP-TV-Z]{16}"
    # its code is shown to whoever asks: only a made-up mailbox of the simulator of Amazon
    shown = r"success\+[a-z0-9]{32}@simulator\.amazonses\.com"
    # what Apple gives an app in place of the address of a person who hides it
    relay = r"[a-z0-9._-]{1,64}@privaterelay\.appleid\.com"
    may = {
        "CHECK_ACCOUNTS": (check % "one" + "\n" + check % "other", "the two people that scripts/lights-accounts-stage-key.mjs makes"),
        "REVIEW_ADDRESS": (shown + "( " + shown + ")?", "one or two made-up addresses at the mailbox simulator of Amazon"),
        "TEST_ADDRESSES": (relay + "( " + relay + "){0,11}", "one to twelve relay addresses of Apple (scripts/lights-accounts-stage-key.mjs testers stores them)"),
    }
    page = {"OIDC_SIGNING_KEYS", "OIDC_SECRET"}
    if set(merged) - set(may) - page != {"AWS_FEDERATION_SIGNING_KEYS", "APP_TOKEN_KEY"}:
        sys.exit("workers-stage/lights-accounts must hold AWS_FEDERATION_SIGNING_KEYS and APP_TOKEN_KEY, may hold %s, and nothing else" % ", ".join([*may, *sorted(page)]))
    for name, (form, what) in may.items():
        if name in merged:
            parts = merged[name].split(" ") if name in ("REVIEW_ADDRESS", "TEST_ADDRESSES") else None
            if not re.fullmatch(form, merged[name]) or (parts is not None and len(set(parts)) != len(parts)):
                sys.exit("%s is not %s" % (name, what))
    try:
        keys = _p256_keys(merged["AWS_FEDERATION_SIGNING_KEYS"], ours)
    except (ValueError, TypeError):
        keys = None
    if not keys or not re.fullmatch(ours + ":[0-9a-f]{64}", merged["APP_TOKEN_KEY"]):
        sys.exit("workers-stage/lights-accounts does not hold the two keys of Lights (scripts/lights-accounts-stage-key.mjs makes them)")
    if set(merged) & page:
        # A key of its own, as for Costume: whoever can sign for AWS must not sign for the page, nor the other way round.
        try:
            signs = _p256_keys(merged["OIDC_SIGNING_KEYS"], r"lights-stage-sign-in-[0-9]{4}-[0-9]{2}-[0-9]{2}")
            aws_d = {k["jwk"]["d"].strip().rstrip("=") for k in keys}
            whole = bool(signs) and all(k["jwk"]["d"].strip().rstrip("=") not in aws_d for k in signs)
        except (ValueError, TypeError, KeyError):
            whole = False
        page_secret = merged.get("OIDC_SECRET", "")
        if not whole or not re.fullmatch(r"[0-9a-f]{64}", page_secret) or page_secret == merged["APP_TOKEN_KEY"].split(":", 1)[1]:
            sys.exit("workers-stage/lights-accounts does not hold both secrets of the sign-in page (scripts/lights-accounts-stage-key.mjs sign-in makes them)")
if sys.argv[1] == "family":
    token = {"FAMILY_DIRECTORY_ACCESS_ID", "FAMILY_DIRECTORY_ACCESS_SECRET"}
    if set(json.loads(os.environ["MANAGED"] or "{}")) != token:
        sys.exit("workers-stage/family/terraform must hold both halves of the token for the directory, and nothing else (family-directory-site.tf)")
    # One key, the one the Worker signs with (scripts/family-visitor-key.sh). Two with a comma are the list for the API, and the Worker
    # would sign nothing with that.
    if set(merged) - token - {"FAMILY_VISITOR_KEY"} or not re.fullmatch(r"[0-9a-f]{64}", merged.get("FAMILY_VISITOR_KEY", "0" * 64)):
        sys.exit("workers-stage/family must hold FAMILY_VISITOR_KEY, one key, and nothing else (scripts/family-visitor-key.sh makes it)")
if sys.argv[1] == "family-identity":
    # The federation signing key, the others if they are there, and nothing else (family-identity-stage.tf). The deploy
    # of the service refuses any other name, and one here could open the service (SERVICE) or give it a wrapping key outside
    # KMS (KEY_WRAP_KEY). A key made for Costume Party or Lights is refused too.
    seed = (r"(?!(?i:costume-|lights-))[A-Za-z0-9_-]{1,32}:[0-9a-f]{64}", "a name and an Ed25519 seed")
    check = r"[a-z]+-[a-z0-9]{32}@family-smoke\.invalid [2-9A-HJKMNP-TV-Z]{16}"
    # drawn, never typed or picked: the code of either is shown to whoever asks
    review = r"(?P<box>check\+[a-z0-9]{32})@family-test\.dolphin-labs\.dev (?P=box)-second@family-test\.dolphin-labs\.dev"
    added = {
        "APP_TOKEN_KEY": ("app-token", *seed),
        "COPIES_SIGNING_KEY": ("copies", *seed),
        "CHECK_ACCOUNTS": ("checks", check + "\n" + check, "two addresses at family-smoke.invalid with a code each"),
        "REVIEW_ADDRESS": ("review", review, "two addresses drawn by the script"),
        "TEST_ADDRESSES": ("tests", " ".join([r"check\+[a-z0-9]{32}@family-test\.dolphin-labs\.dev"] * 10), "ten addresses drawn by the script"),
    }
    if set(merged) - set(added) != {"AWS_FEDERATION_SIGNING_KEYS"}:
        sys.exit("workers-stage/family-identity must hold AWS_FEDERATION_SIGNING_KEYS, may hold %s, and nothing else" % ", ".join(added))
    for name, (word, form, what) in added.items():
        if name in merged and not re.fullmatch(form, merged[name]):
            sys.exit("%s is not %s (scripts/family-identity-stage-key.mjs %s makes it)" % (name, what, word))
    try:
        keys = json.loads(merged["AWS_FEDERATION_SIGNING_KEYS"])
        whole = bool(keys) and all(
            isinstance(k["kid"], str) and k["kid"] and not k["kid"].lower().startswith(("costume-", "lights-"))
            and k["jwk"]["crv"] == "P-256" and k["jwk"]["d"]
            for k in keys
        )
    except (ValueError, TypeError, KeyError):
        whole = False
    if not whole:
        sys.exit("AWS_FEDERATION_SIGNING_KEYS is not a list of P-256 signing keys (scripts/family-identity-stage-key.mjs makes it)")
if sys.argv[1] == "costume-accounts":
    # Its two keys, the secret of its Google web client, the two of the sign-in in its app, the one shown address, those of the test people and that of the owner if they are there, and nothing else (costume-accounts-stage.tf). One made for the accounts of Family is refused: its name says whose it is.
    ours = r"costume-stage-[0-9]{4}-[0-9]{2}-[0-9]{2}"
    app = {"OIDC_SIGNING_KEYS", "OIDC_SECRET"}
    if set(merged) - {"GOOGLE_CLIENT_SECRET", "REVIEW_ADDRESS", "TEST_ADDRESSES", "PERSON_ADDRESS"} - app != {"AWS_FEDERATION_SIGNING_KEYS", "APP_TOKEN_KEY"}:
        sys.exit("workers-stage/costume-accounts must hold AWS_FEDERATION_SIGNING_KEYS and APP_TOKEN_KEY, may hold GOOGLE_CLIENT_SECRET, OIDC_SIGNING_KEYS, OIDC_SECRET, REVIEW_ADDRESS, TEST_ADDRESSES and PERSON_ADDRESS, and nothing else")
    # its code is shown to whoever asks: only a made-up mailbox of the simulator of Amazon
    if "REVIEW_ADDRESS" in merged and not re.fullmatch(r"success\+[a-z0-9]{32}@simulator\.amazonses\.com", merged["REVIEW_ADDRESS"]):
        sys.exit("REVIEW_ADDRESS is not a made-up address at the mailbox simulator of Amazon (scripts/costume-accounts-stage-key.mjs review draws it)")
    # what Apple gives an app in place of the address of a person who hides it: no other address can be let in by this list
    people = merged.get("TEST_ADDRESSES")
    if people is not None:
        each = people.split(" ")
        if len(each) > 12 or len(set(each)) != len(each) or not all(re.fullmatch(r"[a-z0-9._-]{1,64}@privaterelay\.appleid\.com", a) for a in each):
            sys.exit("TEST_ADDRESSES is not one to twelve relay addresses of Apple (scripts/costume-accounts-stage-key.mjs testers stores them)")
    # the one real person who is let in and mailed: one address, and none that is on another list
    person = merged.get("PERSON_ADDRESS")
    if person is not None and (not re.fullmatch(r"[a-z0-9._+-]+@([a-z0-9-]+\.)+[a-z0-9-]+", person) or person in (people or "").split(" ") or person == merged.get("REVIEW_ADDRESS")):
        sys.exit("PERSON_ADDRESS is not the one address of the owner (scripts/costume-accounts-stage-key.mjs owner stores it)")
    if not re.fullmatch(r"GOCSPX-[A-Za-z0-9_-]{20,64}", merged.get("GOOGLE_CLIENT_SECRET", "GOCSPX-" + "-" * 28)):
        sys.exit("GOOGLE_CLIENT_SECRET is not the secret of a Google web client (scripts/costume-accounts-stage-key.mjs google stores it)")
    try:
        keys = _p256_keys(merged["AWS_FEDERATION_SIGNING_KEYS"], ours)
    except (ValueError, TypeError):
        keys = None
    if not keys or not re.fullmatch(ours + ":[0-9a-f]{64}", merged["APP_TOKEN_KEY"]):
        sys.exit("workers-stage/costume-accounts does not hold the two keys of Costume (scripts/costume-accounts-stage-key.mjs makes them)")
    if set(merged) & app:
        # The access tokens of the app have a key of their own: the one for AWS would let whoever can sign the one sign the other.
        try:
            signs = _p256_keys(merged["OIDC_SIGNING_KEYS"], r"costume-stage-sign-in-[0-9]{4}-[0-9]{2}-[0-9]{2}")
            fed_d = {k["jwk"]["d"].strip().rstrip("=") for k in keys}
            whole = bool(signs) and all(k["jwk"]["d"].strip().rstrip("=") not in fed_d for k in signs)
        except (ValueError, TypeError, KeyError):
            whole = False
        oidc_secret = merged.get("OIDC_SECRET", "")
        if not whole or not re.fullmatch(r"[0-9a-f]{64}", oidc_secret) or oidc_secret == merged["APP_TOKEN_KEY"].split(":", 1)[1]:
            sys.exit("workers-stage/costume-accounts does not hold both secrets of the sign-in in the app (scripts/costume-accounts-stage-key.mjs sign-in makes them)")
if sys.argv[1] == "lights":
    # Refused on either site: from a container it would reach the site that does not hold tracking.
    if "LIGHTS_TRACKING_API_KEY" in merged:
        sys.exit("LIGHTS_TRACKING_API_KEY is in a container: each name has one owner (lights/tracking-api-key)")
    tracking = os.environ.get("TRACKING", "").strip()
    if tracking:
        merged["LIGHTS_TRACKING_API_KEY"] = tracking
if sys.argv[1] == "lights-accounts" and os.environ.get("TEST_PEOPLE"):
    # After the container was judged: there only relay addresses of Apple may stand, and here only what Terraform drew.
    try:
        people = json.loads(os.environ["TEST_PEOPLE"])["addresses"]
        drawn = isinstance(people, list) and bool(people) and len(set(people)) == len(people) and all(re.fullmatch(r"lights-test\+[a-z0-9]{32}@dolphin-labs\.dev", a) for a in people)
    except (ValueError, TypeError, KeyError):
        drawn = False
    if not drawn:
        sys.exit("workers-stage-agents/lights-test-people does not hold the drawn addresses (lights-test-people.tf)")
    everybody = merged.get("TEST_ADDRESSES", "").split() + people
    if len(everybody) > 12:
        sys.exit("TEST_ADDRESSES would hold %d, and the service takes twelve: store fewer relay addresses (scripts/lights-accounts-stage-key.mjs testers)" % len(everybody))
    merged["TEST_ADDRESSES"] = " ".join(everybody)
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
print("workers-stage/%s: loading %d names into %s: %s" % (sys.argv[1], len(merged), sys.argv[2], ", ".join(sorted(merged))), file=sys.stderr)
sys.stdout.write(json.dumps(merged))
' "$SITE" "$WORKER")
unset OUT_OF_BAND MANAGED MUSICKIT APPLE_KEY TRACKING FLAGS_STOP TEST_PEOPLE

export CLOUDFLARE_ACCOUNT_ID=$ACCOUNT_ID
CLOUDFLARE_API_TOKEN=$(aws secretsmanager get-secret-value --region us-west-1 --secret-id cloudflare-workers-deploy-token --query SecretString --output text | tr -d '\n')
export CLOUDFLARE_API_TOKEN
printf '%s' "$JSON" | (cd /tmp && npx --yes wrangler@4.147.0 secret bulk --name "$WORKER" 2>&1 | grep -E "Successfully|Error|✘" | sed 's/^/  wrangler: /')
unset JSON CLOUDFLARE_API_TOKEN
