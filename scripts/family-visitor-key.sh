#!/bin/bash
# The key by which Family's staging website tells the API who its visitor is, given to both sides without anybody seeing it
# (README.md, "Family staging's visitor key"). Run it on a jumpbox, from this repository.
#
#   scripts/family-visitor-key.sh load      makes the key if there is none, and brings both sides to it
#   scripts/family-visitor-key.sh change    makes a new one, and brings both sides to that. Sign-in goes on throughout
#
# Both start from what is there and end with one key on both sides. If either stops on the way, `load` finishes it.
#
# The API always knows the key that the Worker signs with: it gets a new key beside the old one, then the Worker gets the new one, and
# only then does the API lose the old one. So the API's copy also says whether an earlier run is unfinished: it has two keys, or not the
# recorded one. That one is finished first, before `change` makes a further key.
#
# A key is made here and goes through pipes and this shell's own variables. It is never an argument, in a file or on the screen. The
# record is workers-stage/family in this account (administration only); the API's copy is constellation/nonprod/family-visitor in
# the Family account.
set -euo pipefail
{ set +x; } 2>/dev/null
cd "$(dirname "$0")/.."

RECORD=workers-stage/family
API=constellation/nonprod/family-visitor
LOCK=/family-staging/visitor-key-change       # there while a run is at it, on any machine
WAIT=${FAMILY_VISITOR_WAIT:-60}              # the API reads its copy again within 30 seconds
MODE=${1:-}
[[ $# == 1 && ( "$MODE" == load || "$MODE" == change ) ]] || { echo "usage: family-visitor-key.sh load|change" >&2; exit 2; }

SAID=$(mktemp)
MINE="" # whether the lock below is this run's
leave() {
  local how=$?
  rm -f "$SAID"
  if [[ -n "$MINE" ]] && ! aws ssm delete-parameter --region us-west-1 --name "$LOCK" >/dev/null 2>&1; then
    echo "the lock is still there: aws ssm delete-parameter --region us-west-1 --name $LOCK" >&2
  fi
  exit "$how"
}
trap leave EXIT
trap 'exit 130' INT TERM HUP
stop() { echo "$1" >&2; exit 1; }
# A name that the caller had exported would hand its new value to every program below, a function's own `local` too, and the loader's JSON.
unset ID SECRET TOKEN KEY KNOWN JSON json value

# A secret that the Worker is given while a deploy of the website uploads can be lost as that deploy goes live. So none may be going on, nor
# have ended since the time given. Asked for by state, since a run that somebody starts again keeps its old place in the list. For the same
# reason the ended ones are read back as far as GitHub lets anybody start one again, 30 days, and two more to be sure.
OLDEST=$(date -u -d "32 days ago" +%Y-%m-%dT%H:%M:%SZ)
quiet() {
  local state n many last page runs="repos/dolphin-labs-hq/dolphin-labs/actions/workflows/family-deploy-web.yml/runs"
  for state in in_progress queued waiting pending requested; do
    n=$(gh api "$runs?status=$state&per_page=1" --jq .total_count) && [[ "$n" == 0 ]] ||
      stop "the website is being deployed, or GitHub didn't say whether it is: $1"
  done
  [[ $# == 2 ]] || return 0
  for ((page = 1; page <= 50; page++)); do
    read -r n many last < <(gh api "$runs?per_page=100&page=$page" \
      --jq "[([.workflow_runs[] | select(.updated_at >= \"$2\")] | length), (.workflow_runs | length), (.workflow_runs[-1].created_at // \"none\")] | map(tostring) | join(\" \")") || true
    [[ "${n:-}" == 0 && "${many:-}" =~ ^[0-9]+$ && -n "${last:-}" ]] ||
      stop "the website was deployed meanwhile, or GitHub didn't say whether it was: $1"
    [[ "$many" == 100 && ! "$last" < "$OLDEST" ]] || return 0
  done
  stop "there are too many deploys of the website to read: $1"
}
quiet "nothing was changed, try again when that has ended"

# The session in the Family account comes first: without it nothing is changed anywhere.
ACCOUNT=$(terraform output -json family_terraform | jq -r .account_id)
[[ "$ACCOUNT" =~ ^[0-9]{12}$ ]] || stop "no Family account in Terraform's outputs"
read -r ID SECRET TOKEN < <(aws sts assume-role --role-arn "arn:aws:iam::${ACCOUNT}:role/OrganizationAccountAccessRole" \
  --role-session-name family-visitor-key --query 'Credentials.[AccessKeyId,SecretAccessKey,SessionToken]' --output text) || true
[[ -n "${ID:-}" && -n "${SECRET:-}" && -n "${TOKEN:-}" && "$TOKEN" != None ]] || stop "no session in the Family account"

# One run at a time, on whichever machine: AWS makes this parameter once and refuses the second. It is taken before anything is read, and goes
# with the run. One that a lost machine left behind is taken away by hand, when nobody is at it.
if ! aws ssm put-parameter --region us-west-1 --name "$LOCK" --type String --value "$(hostname) $(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  --no-overwrite >/dev/null 2>"$SAID"; then
  grep -q ParameterAlreadyExists "$SAID" || { sed 's/^/  /' "$SAID" >&2; stop "the lock could not be taken: nothing was changed"; }
  echo "a run is at it already, or one never got to its end. Where, and since when:" >&2
  aws ssm get-parameter --region us-west-1 --name "$LOCK" --query Parameter.Value --output text >&2 || true
  stop "if nobody is at it: aws ssm delete-parameter --region us-west-1 --name $LOCK, then run load"
fi
MINE=1

here() { aws secretsmanager "$@" --region us-west-1 --output text; }
family() (
  export AWS_ACCESS_KEY_ID="$ID" AWS_SECRET_ACCESS_KEY="$SECRET" AWS_SESSION_TOKEN="$TOKEN"
  unset AWS_PROFILE AWS_DEFAULT_PROFILE # either makes the CLI ignore the session
  here "$@"
)

# held WHERE SECRET NAME: what is held there, or nothing if there is no value. Only that answer means none: any other may hide a key in use.
held() {
  local json
  if ! json=$("$1" get-secret-value --secret-id "$2" --query SecretString 2>"$SAID"); then
    grep -q ResourceNotFoundException "$SAID" && return 0
    { echo "could not read $2:"; sed 's/^/  /' "$SAID"; } >&2
    return 1
  fi
  printf %s "$json" | jq -re --arg name "$3" '.[$name] | strings | select(length > 0 and all(explode[]; . > 32))' 2>/dev/null || { echo "$2 does not hold $3" >&2; return 1; }
}
# put WHERE SECRET NAME VALUE [more]
put() {
  local where=$1 secret=$2 name=$3 value=$4
  shift 4
  printf %s "$value" | jq -Rsc --arg name "$name" '{($name): .}' |
    "$where" put-secret-value --secret-id "$secret" --secret-string file:///dev/stdin --query Name "$@" >/dev/null
}
one() { [[ "$1" =~ ^[0-9a-f]{64}$ ]]; }
new_key() { KEY=$(openssl rand -hex 32) && one "$KEY" || stop "no key could be made"; }

# Brings both sides to the recorded key, from whatever they have.
settle() {
  if [[ "$KNOWN" != "$KEY" ]]; then
    if [[ ",$KNOWN," != *",$KEY,"* ]]; then
      # Of two keys the first is the newer. Only if the record was lost in the middle of a change can the Worker be at the second.
      [[ "$KNOWN" != *,* ]] || echo "the API had two keys and not the recorded one: for about a minute the website's visitors may share one limit"
      KNOWN="$KEY${KNOWN:+,${KNOWN%%,*}}"
      put family "$API" FAMILY_VISITOR_KEYS "$KNOWN"
    fi
    # The API knows it, beside the one the Worker may still sign with. An earlier run may have got here a moment ago, so this waits
    # either way.
    echo "the API has it"
    sleep "$WAIT"
  fi
  local again="the API still knows every key in use: run load when that has ended" began
  quiet "$again"
  began=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  FAMILY_VISITOR_KEY_TOO=1 scripts/workers-stage-secrets.sh family
  quiet "$again" "$began"
  if [[ "$KNOWN" != "$KEY" ]]; then
    sleep "$WAIT" # until every copy of the Worker has it
    KNOWN=$KEY
    put family "$API" FAMILY_VISITOR_KEYS "$KNOWN"
    echo "the API has only this one now"
  fi
}

KEY=$(held here "$RECORD" FAMILY_VISITOR_KEY)
KNOWN=$(held family "$API" FAMILY_VISITOR_KEYS)
[[ -z "$KEY" ]] || one "$KEY" || stop "$RECORD does not hold one key: nothing was changed"
[[ -z "$KNOWN" || "$KNOWN" =~ ^[0-9a-f]{64}(,[0-9a-f]{64})?$ ]] || stop "$API does not hold one or two keys: nothing was changed"

if [[ -z "$KEY" ]]; then
  [[ "$MODE" == load ]] || stop "there is no key to change yet: run load"
  new_key
  # A name and no secret: AWS refuses a second first key made under it, on another jumpbox too.
  put here "$RECORD" FAMILY_VISITOR_KEY "$KEY" --client-request-token family-staging-visitor-key-first-value
  echo "made the first key"
elif [[ "$MODE" == change ]]; then
  if [[ "$KNOWN" != "$KEY" ]]; then
    echo "an earlier run wasn't finished: finishing it first"
    settle
  fi
  new_key
  put here "$RECORD" FAMILY_VISITOR_KEY "$KEY"
  echo "made a new key"
fi
settle

# Somebody may have written there by hand.
[[ "$(held here "$RECORD" FAMILY_VISITOR_KEY)" == "$KEY" && "$(held family "$API" FAMILY_VISITOR_KEYS)" == "$KEY" ]] ||
  stop "the key was changed from somewhere else meanwhile: run load"
echo "both sides were given the same key"
