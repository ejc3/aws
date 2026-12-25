#!/bin/bash
# Gives the alarms of one of Family's accounts the Telegram bot's token and the owner's chat. Run it on a jumpbox, right after the apply
# that made the empty secret (modules/family-alerts-secret).
#
#   scripts/family-alerts-secret.sh production|backup
#
# Both values come from this account: family/telegram-bot, which the owner fills once with the token from @BotFather, and alerts/telegram. In a
# chat with one person, Telegram's number for it is the same for every bot. They go through pipes, and never into an argument, a file or onto the screen. It can be run again at any time.
set -euo pipefail
{ set +x; } 2>/dev/null
case "${1:-}:$#" in
  production:1) POINTER=/infra/family-prod ;;
  backup:1) POINTER=/infra/family-backup ;;
  *) echo "usage: family-alerts-secret.sh production|backup" >&2; exit 2 ;;
esac
unset ACCOUNT ID SECRET TOKEN line # an exported name would hand its new value to every program below

ACCOUNT=$(aws ssm get-parameter --region us-west-1 --name "$POINTER" --query Parameter.Value --output text | jq -r .account_id)
[[ "$ACCOUNT" =~ ^[0-9]{12}$ ]] || { echo "no account in $POINTER" >&2; exit 1; }
read -r ID SECRET TOKEN < <(aws sts assume-role --role-arn "arn:aws:iam::${ACCOUNT}:role/FamilyAccountBootstrapRole" \
  --role-session-name family-alerts --query 'Credentials.[AccessKeyId,SecretAccessKey,SessionToken]' --output text) || true
[[ -n "${ID:-}" && -n "${SECRET:-}" && -n "${TOKEN:-}" && "$TOKEN" != None ]] || { echo "no session in the $1 account" >&2; exit 1; }

value() { aws secretsmanager get-secret-value --region us-west-1 --secret-id "$1" --query SecretString --output text; }
there() (
  export AWS_ACCESS_KEY_ID="$ID" AWS_SECRET_ACCESS_KEY="$SECRET" AWS_SESSION_TOKEN="$TOKEN"
  unset AWS_PROFILE AWS_DEFAULT_PROFILE # either makes the CLI ignore the session
  # Nothing on stdin means that one of the two wasn't there: then nothing is written.
  IFS= read -r line && printf %s "$line" | aws secretsmanager put-secret-value --region us-west-1 --secret-id family-alerts/telegram \
    --secret-string file:///dev/stdin --query Name --output text
)
{ value family/telegram-bot && value alerts/telegram; } |
  jq -sce '{bot_token: .[0].TELEGRAM_BOT_TOKEN, chat_id: (.[1].chat_id | tostring)}
    | select((.bot_token | type == "string" and test("\\A[0-9]{1,20}:[A-Za-z0-9_-]{1,128}\\z")) and (.chat_id | test("\\A[1-9][0-9]{0,23}\\z")))' | there ||
  { echo "nothing was put: one of the two has no value or not a whole one, the owner's chat is a group, or the secret isn't there yet" >&2; exit 1; }
echo "now look at every alarm once (README.md, runbook, step 1): one that went off before this told nobody"
