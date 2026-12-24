#!/bin/bash
# Gives Family's staging server its Access token for the directory (family-directory-access.tf; README, "Family's server at the
# directory"). Run it on the primary jumpbox, in the applied checkout, after dolphin-labs' apply that makes the container:
#
#   scripts/family-directory-access.sh
#
# Both halves go from this account's container into the Family account's through pipes, and never into an argument, a file or onto the
# screen. The container there holds nothing else, so it is written whole, and nobody has to read it. It can be run again at any time.
set -euo pipefail
{ set +x; } 2>/dev/null
[[ $# == 0 ]] || { echo "usage: family-directory-access.sh" >&2; exit 2; }
unset ACCOUNT ID SECRET TOKEN line # an exported name would hand its new value to every program below
FROM=family-stage/directory-access
TO=constellation/nonprod/family-directory-access

ACCOUNT=$(terraform output -json family_terraform | jq -r .account_id)
[[ "$ACCOUNT" =~ ^[0-9]{12}$ ]] || { echo "no Family account in Terraform's outputs: run this in the applied checkout" >&2; exit 1; }
read -r ID SECRET TOKEN < <(aws sts assume-role --role-arn "arn:aws:iam::${ACCOUNT}:role/OrganizationAccountAccessRole" \
  --role-session-name family-directory-access --query 'Credentials.[AccessKeyId,SecretAccessKey,SessionToken]' --output text) || true
# With no session nothing is written: this account's own credentials would write in the wrong account.
[[ -n "${ID:-}" && -n "${SECRET:-}" && -n "${TOKEN:-}" && "$TOKEN" != None ]] || { echo "no session in the Family account" >&2; exit 1; }

there() (
  export AWS_ACCESS_KEY_ID="$ID" AWS_SECRET_ACCESS_KEY="$SECRET" AWS_SESSION_TOKEN="$TOKEN"
  unset AWS_PROFILE AWS_DEFAULT_PROFILE # either makes the CLI ignore the session
  # Nothing on stdin means that the token wasn't there whole: then nothing is written.
  IFS= read -r line && printf %s "$line" | aws secretsmanager put-secret-value --region us-west-1 --secret-id "$TO" \
    --secret-string file:///dev/stdin --query Name --output text
)
aws secretsmanager get-secret-value --region us-west-1 --secret-id "$FROM" --query SecretString --output text |
  jq -ce 'select(type == "object" and (keys == ["FAMILY_DIRECTORY_ACCESS_ID", "FAMILY_DIRECTORY_ACCESS_SECRET"]) and all(.[]; type == "string")
    and (.FAMILY_DIRECTORY_ACCESS_ID | test("\\A[!-~]{8,200}[.]access\\z")) and (.FAMILY_DIRECTORY_ACCESS_SECRET | test("\\A[!-~]{32,200}\\z")))' | there ||
  { echo "could not store it, or could not hear that it was stored. AWS's own words are above, if it said any. Else $FROM doesn't hold the whole token (it comes with the apply here). $TO comes with dolphin-labs' apply. Then run this again" >&2; exit 1; }
