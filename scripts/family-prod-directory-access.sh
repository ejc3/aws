#!/bin/bash
# Gives production's two callers of the identity service their Access tokens (family-prod-identity.tf; README, "Family production's
# key service"). Run it on the primary jumpbox, in the applied checkout:
#
#   scripts/family-prod-directory-access.sh server    after Family's stack has made the secret in Family's production account
#   scripts/family-prod-directory-access.sh website   after the Worker family-web has been put up
#
# Both halves go from this account's secret through pipes, never into an argument, a file or onto the screen. The server's secret
# there holds nothing else, so it is written whole. The Worker keeps its other secrets. Either can be run again at any time.
set -euo pipefail
{ set +x; } 2>/dev/null
case "${1:-}:$#" in
  server:1) FROM=family-prod/directory-access ;;
  website:1) FROM=workers-prod/family-web/terraform ;;
  *) echo "usage: family-prod-directory-access.sh server|website" >&2; exit 2 ;;
esac
unset ACCOUNT ID SECRET TOKEN CLOUDFLARE_API_TOKEN JSON line # an exported name would hand its new value to every program below

held() { aws secretsmanager get-secret-value --region us-west-1 --secret-id "$1" --query SecretString --output text; }
# The record, if it holds the whole token and nothing else.
halves() {
  held "$FROM" |
    jq -ce 'select(type == "object" and (keys == ["FAMILY_DIRECTORY_ACCESS_ID", "FAMILY_DIRECTORY_ACCESS_SECRET"]) and all(.[]; type == "string")
      and (.FAMILY_DIRECTORY_ACCESS_ID | test("\\A[!-~]{8,200}[.]access\\z")) and (.FAMILY_DIRECTORY_ACCESS_SECRET | test("\\A[!-~]{32,200}\\z")))'
}
JSON=$(halves) || { echo "$FROM doesn't hold the whole token: it comes with the apply of family_prod_identity_callers_enabled. Nothing was stored" >&2; exit 1; }

if [[ "$1" == server ]]; then
  TO=$(terraform output -raw family_prod_identity_server_secret) || TO=""
  [[ "$TO" =~ ^constellation/[a-z]+/family-directory-access$ ]] || { echo "Terraform names no secret for the server: run this in the applied checkout. Nothing was stored" >&2; exit 1; }
  ACCOUNT=$(aws ssm get-parameter --region us-west-1 --name /infra/family-prod --query Parameter.Value --output text | jq -r .account_id)
  [[ "$ACCOUNT" =~ ^[0-9]{12}$ ]] || { echo "no account in /infra/family-prod. Nothing was stored" >&2; exit 1; }
  read -r ID SECRET TOKEN < <(aws sts assume-role --role-arn "arn:aws:iam::${ACCOUNT}:role/FamilyAccountBootstrapRole" \
    --role-session-name family-directory-access --query 'Credentials.[AccessKeyId,SecretAccessKey,SessionToken]' --output text) || true
  # With no session nothing is written: this account's own credentials would write in the wrong account.
  [[ -n "${ID:-}" && -n "${SECRET:-}" && -n "${TOKEN:-}" && "$TOKEN" != None ]] || { echo "no session in Family's production account. Nothing was stored" >&2; exit 1; }
  there() (
    export AWS_ACCESS_KEY_ID="$ID" AWS_SECRET_ACCESS_KEY="$SECRET" AWS_SESSION_TOKEN="$TOKEN"
    unset AWS_PROFILE AWS_DEFAULT_PROFILE # either makes the CLI ignore the session
    aws secretsmanager "$@"
  )
  there describe-secret --region us-west-1 --secret-id "$TO" --query Name --output text >/dev/null </dev/null ||
    { echo "$TO is not there in Family's production account, or could not be looked at (AWS's words are above). Family's stack makes it. Nothing was stored" >&2; exit 1; }
  printf %s "$JSON" | there put-secret-value --region us-west-1 --secret-id "$TO" --secret-string file:///dev/stdin --query Name --output text ||
    { echo "could not store it, or could not hear that it was stored (AWS's words are above). Run this again" >&2; exit 1; }
else
  export CLOUDFLARE_ACCOUNT_ID
  CLOUDFLARE_ACCOUNT_ID=$(terraform output -raw family_prod_identity_account_id) || CLOUDFLARE_ACCOUNT_ID=""
  [[ "$CLOUDFLARE_ACCOUNT_ID" =~ ^[0-9a-f]{32}$ ]] || { echo "no Cloudflare account in Terraform's outputs: run this in the applied checkout. Nothing was stored" >&2; exit 1; }
  CLOUDFLARE_API_TOKEN=$(held cloudflare-workers-deploy-token | tr -d '\n')
  export CLOUDFLARE_API_TOKEN
  # Wrangler would make a Worker that is not there, so it is asked first.
  (cd /tmp && npx --yes wrangler@4.147.0 secret list --name family-web >/dev/null </dev/null) ||
    { echo "the Worker family-web is not there, or could not be looked at (Wrangler's words are above). Put it up first. Nothing was stored" >&2; exit 1; }
  printf %s "$JSON" | (cd /tmp && npx --yes wrangler@4.147.0 secret bulk --name family-web 2>&1 | grep -E "Successfully|Error|ERROR" | sed 's/^/  wrangler: /') ||
    { echo "could not store it, or could not hear that it was stored. Run this again" >&2; exit 1; }
fi
