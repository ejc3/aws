#!/bin/bash
# Gives production's website the keys it signs its visitors' addresses with, one towards Family's server and one towards the key
# service, so that sign-in limits count each visitor and not the website as one (dolphin-labs docs/family/FAMILY.md). Run it on the
# primary jumpbox, in the applied checkout, once the Worker `family-web` is up, Family's stack is applied and the key service is
# released:
#
#   scripts/family-prod-visitor-keys.sh                 makes both keys and gives each to its two sides
#   scripts/family-prod-visitor-keys.sh COMMAND ...     the same, then runs the command with the look's own key in FAMILY_CHECK_KEY
#                                                       (dolphin-labs apps/family/web/scripts/production-look.mjs)
#
# Every run makes all of them anew, so one that stopped halfway is simply run again. A key that only one side has yet stops nobody:
# until both have it the visitors share one limit. Nothing is kept here: no key is an argument, in a file or on the screen, and the
# AWS CLI reads no configuration or credentials file, so that no setting there records it.
set -euo pipefail
{ set +x; } 2>/dev/null
set +a
unset ACCOUNT ID SECRET TOKEN account web directory api_key directory_key check_key # an exported name would hand its value on
export AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null
stop() { echo "$1" >&2; exit 1; }
held() { aws secretsmanager get-secret-value --region us-west-1 --secret-id "$1" --query SecretString --output text; }

API=constellation/prod/family-visitor
RUNS=repos/dolphin-labs-hq/dolphin-labs/actions/workflows/deploy-family-identity-prod.yml/runs
# A secret that a Worker is given while a release uploads can be lost as that release goes live.
for state in requested waiting pending queued in_progress; do
  n=$(gh api "$RUNS?status=$state&per_page=1" --jq .total_count) && [[ "$n" == 0 ]] ||
    stop "a release of the key service is queued or running, or GitHub didn't say whether one is. Nothing was stored"
done

account=$(terraform output -raw family_prod_identity_account_id) || account=""
[[ "$account" =~ ^[0-9a-f]{32}$ ]] || stop "no Cloudflare account in Terraform's outputs: run this in the applied checkout. Nothing was stored"
directory=$(terraform output -raw family_prod_identity_deploy_token) || directory=""
web=$(held cloudflare-workers-deploy-token | tr -d '\n') || web=""
[[ "$directory" =~ ^[A-Za-z0-9_-]+$ && "$web" =~ ^[A-Za-z0-9_-]+$ ]] || stop "a deploy token could not be read. Nothing was stored"

ACCOUNT=$(aws ssm get-parameter --region us-west-1 --name /infra/family-prod --query Parameter.Value --output text | jq -r .account_id) || ACCOUNT=""
[[ "$ACCOUNT" =~ ^[0-9]{12}$ ]] || stop "no account in /infra/family-prod. Nothing was stored"
read -r ID SECRET TOKEN < <(aws sts assume-role --role-arn "arn:aws:iam::${ACCOUNT}:role/FamilyAccountBootstrapRole" \
  --role-session-name family-visitor-keys --query 'Credentials.[AccessKeyId,SecretAccessKey,SessionToken]' --output text) || true
# With no session nothing is written: this account's own credentials would write in the wrong account.
[[ -n "${ID:-}" && -n "${SECRET:-}" && -n "${TOKEN:-}" && "$TOKEN" != None ]] || stop "no session in Family's production account. Nothing was stored"
there() (
  export AWS_ACCESS_KEY_ID="$ID" AWS_SECRET_ACCESS_KEY="$SECRET" AWS_SESSION_TOKEN="$TOKEN"
  unset AWS_PROFILE AWS_DEFAULT_PROFILE # either makes the CLI ignore the session
  aws secretsmanager "$@"
)
there describe-secret --region us-west-1 --secret-id "$API" --query Name --output text >/dev/null </dev/null ||
  stop "$API is not there in Family's production account, or could not be looked at (AWS's words are above). Family's stack makes it. Nothing was stored"

# worker WORKER TOKEN, after the rest of a curl config on stdin: the token and the value are never arguments.
worker() {
  { printf 'header = "Authorization: Bearer %s"\n' "$2"; cat; } | curl -q --proto '=https' --max-time 30 --silent --show-error --config - \
    "https://api.cloudflare.com/client/v4/accounts/$account/workers/scripts/$1/secrets"
}
for one in "family-web $web" "family-identity $directory"; do
  worker "${one% *}" "${one#* }" </dev/null | jq -e '.success == true' >/dev/null ||
    stop "the Worker ${one% *} is not there, or could not be looked at. Nothing was stored"
done
# give WORKER TOKEN NAME, the value on stdin
give() {
  jq -Rr --arg name "$3" '"request = \"PUT\"\nheader = \"Content-Type: application/json\"\ndata-raw = " + ({name: $name, text: ., type: "secret_text"} | tojson | tojson)' |
    worker "$1" "$2" | jq -e --arg name "$3" '.success == true and .result.name == $name' >/dev/null ||
    stop "could not store $3 at $1, or could not hear that it was stored. Run this again"
  echo "  $1: $3 stored"
}

drawn() { openssl rand -hex 32; }
api_key=$(drawn) && directory_key=$(drawn) && check_key=$(drawn) || stop "no key could be made. Nothing was stored"
for key in "$api_key" "$directory_key" "$check_key"; do [[ "$key" =~ ^[0-9a-f]{64}$ ]] || stop "no key could be made. Nothing was stored"; done

# Whoever checks a signature first, then whoever signs.
printf %s "$api_key" | jq -Rc '{FAMILY_VISITOR_KEYS: .}' |
  there put-secret-value --region us-west-1 --secret-id "$API" --secret-string file:///dev/stdin --query Name --output text >/dev/null ||
  stop "could not store it at $API, or could not hear that it was stored (AWS's words are above). Run this again"
echo "  Family's server: FAMILY_VISITOR_KEYS stored"
printf %s "$directory_key" | give family-identity "$directory" VISITOR_KEYS
printf %s "$api_key" | give family-web "$web" FAMILY_VISITOR_KEY
printf %s "$directory_key" | give family-web "$web" FAMILY_DIRECTORY_VISITOR_KEY
printf %s "$check_key" | give family-web "$web" FAMILY_CHECK_KEY
echo "both sides were given the same keys"

[[ $# -eq 0 ]] || FAMILY_CHECK_KEY=$check_key "$@"
