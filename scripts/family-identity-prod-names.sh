#!/usr/bin/env bash
# Puts the addresses that may sign in to Family production's key service into the Worker `family-identity`, as the secret
# SIGN_IN_NAMES: the addresses with one space between each. Run it on a jumpbox, in the applied checkout (README.md, "Family
# production's key service"):
#   family-identity-prod-names.sh
# It asks for the whole list on one line, separated by spaces, twice, without showing it. The list replaces the one that is there.
# Before that, each address that production's account has not confirmed with Amazon is asked to confirm; no other identity there
# is touched. It uses the Worker's own deploy token, which it reads from Terraform's state. The addresses go through pipes and
# this shell's own variables: never an argument, a file or the screen. Only how many there are is printed. If something can't be
# told, or a release of the service is running or queued, nothing is put.
{ set +x; } 2>/dev/null
set -euo pipefail
set +a

[[ $# -eq 0 ]] || { echo "usage: scripts/family-identity-prod-names.sh" >&2; exit 2; }
# A name that the caller had exported would hand its new value to every program below.
unset first second addresses address count listed state stored ACCOUNT ID SECRET TOKEN cf_token cf_account CLOUDFLARE_API_TOKEN
stop() { echo "$1" >&2; exit 1; }
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
held() { (cd "$here/.." && terraform output -raw "$1" </dev/null); }
cf_token=$(held family_prod_identity_deploy_token) && cf_account=$(held family_prod_identity_account_id) ||
  stop "Terraform has no deploy token to give: apply the first switch in this checkout; nothing was put"
[[ $cf_token =~ ^[A-Za-z0-9_-]+$ && $cf_account =~ ^[0-9a-f]{32}$ ]] ||
  stop "what Terraform gave is no token and account id; nothing was put"

WORKER=family-identity
NAME=SIGN_IN_NAMES
url="https://api.cloudflare.com/client/v4/accounts/$cf_account/workers/scripts/$WORKER/secrets"

# A secret that the Worker is given while a release uploads can be lost as that release goes live. So none may be running or
# queued, nor, with a time given, have ended since it. Asked for by state, since a run that somebody starts again keeps its old
# place in the list; for the same reason ended ones are read back 32 days, past what GitHub lets anybody start again.
OLDEST=$(date -u -d "32 days ago" +%Y-%m-%dT%H:%M:%SZ)
quiet() {
  local state n many last page runs="repos/dolphin-labs-hq/dolphin-labs/actions/workflows/deploy-family-identity-prod.yml/runs"
  for state in in_progress queued waiting pending requested; do
    n=$(gh api "$runs?status=$state&per_page=1" --jq .total_count </dev/null) && [[ "$n" == 0 ]] ||
      stop "the key service is being released, or GitHub didn't say whether it is: $1"
  done
  [[ $# == 2 ]] || return 0
  for ((page = 1; page <= 50; page++)); do
    n="" many="" last=""
    read -r n many last < <(gh api "$runs?per_page=100&page=$page" \
      --jq "[([.workflow_runs[] | select(.updated_at >= \"$2\")] | length), (.workflow_runs | length), (.workflow_runs[-1].created_at // \"none\")] | map(tostring) | join(\" \")" </dev/null) || true
    [[ "$n" == 0 && "$many" =~ ^[0-9]+$ && -n "$last" ]] ||
      stop "the key service was released meanwhile, or GitHub didn't say whether it was: $1"
    [[ "$many" == 100 && ! "$last" < "$OLDEST" ]] || return 0
  done
  stop "there are too many releases of the key service to read: $1"
}

# Reads the list on stdin. `check`: says how many addresses it has, or which rule one breaks, by its place and never by itself.
# `list` and `put`: write a curl config, the headers and for `put` the body, to stdout, which is always a pipe to curl.
names() {
  CLOUDFLARE_API_TOKEN="$cf_token" node -e '
    const [what, name] = process.argv.slice(1);
    let input = "";
    process.stdin.setEncoding("utf8").on("data", (d) => (input += d)).on("end", () => {
      const list = input.split(" ").filter(Boolean);
      const no = (why) => { console.error(`${why}: nothing was put`); process.exit(1); };
      const nth = (n) => n + (n % 100 > 10 && n % 100 < 14 ? "th" : ["th", "st", "nd", "rd"][n % 10] ?? "th");
      if (what === "check") {
        if (!list.length) no("no address was given");
        if (list.length > 20) no("there are more than 20 addresses");
        const seen = new Set();
        list.forEach((address, i) => {
          const bad = (rule) => no(`the ${nth(i + 1)} address ${rule}`);
          if (/[^\x00-\x7f]/.test(address)) bad("has a character that is not ASCII");
          if (/[\x00-\x20\x7f]/.test(address)) bad("has whitespace or a control character in it");
          if (/[,;<>"\\]/.test(address)) bad("has a comma, semicolon, angle bracket, quote or backslash");
          const parts = address.split("@");
          if (parts.length !== 2 || !parts[0]) bad("does not have exactly one @ with something before it");
          const domain = parts[1].toLowerCase();
          if (!/^[^.]+(\.[^.]+)+$/.test(domain)) bad("has no dot in its domain, or an empty part there");
          if (domain.endsWith(".invalid")) bad("is at a domain ending .invalid");
          if (`.${domain}`.endsWith(".family-smoke.dolphin-labs.dev")) bad("is at the domain of the checks");
          if (seen.has(address.toLowerCase())) bad("is there twice");
          seen.add(address.toLowerCase());
        });
        return console.log(list.length);
      }
      const quoted = (v) => `"${v.replaceAll("\\", "\\\\").replaceAll("\"", "\\\"")}"`;
      const lines = [`header = ${quoted(`Authorization: Bearer ${process.env.CLOUDFLARE_API_TOKEN}`)}`];
      if (what === "put") {
        lines.push(`header = "Content-Type: application/json"`, `request = "PUT"`);
        lines.push(`data-raw = ${quoted(JSON.stringify({ name, text: list.join(" "), type: "secret_text" }))}`);
      }
      process.stdout.write(lines.join("\n") + "\n");
    });
  ' -- "$1" "$NAME"
}
call() { curl -q --proto '=https' --max-time 30 --silent --show-error --config - "$url"; }

# Reads an answer of the API on stdin. `list`: says "there" or "absent". `put`: says "stored". Anything else is a failure.
answer() {
  node -e '
    const [what, name] = process.argv.slice(1);
    let body = "";
    process.stdin.on("data", (d) => (body += d)).on("end", () => {
      let a;
      try { a = JSON.parse(body); } catch { process.exit(1); }
      const codes = Array.isArray(a?.errors) ? a.errors.map((e) => Number(e?.code)).filter(Boolean) : [];
      if (a?.success !== true) {
        if (codes.length) console.error(`Cloudflare error code ${codes.join(", ")}`);
        process.exit(1);
      }
      if (what === "put") return a.result?.name === name ? console.log("stored") : process.exit(1);
      if (!Array.isArray(a.result) || !a.result.every((s) => typeof s?.name === "string")) process.exit(1);
      console.log(a.result.some((s) => s.name === name) ? "there" : "absent");
    });
  ' -- "$1" "$NAME"
}

quiet "nothing was put, run this again when that has ended"
unclear="could not tell whether $WORKER has $NAME; nothing was put"
listed=$(names list </dev/null | call) || stop "$unclear"
state=$(printf '%s' "$listed" | answer list) || stop "$unclear. Has the first release deployed code, and may the token read the Worker's secrets?"
case $state in
  absent) done_word=set ;;
  there) done_word=replaced ;;
  *) stop "$unclear" ;;
esac

# The session in production's account, before anything is typed.
ACCOUNT=$(aws ssm get-parameter --region us-west-1 --name /infra/family-prod --query Parameter.Value --output text </dev/null | jq -r .account_id) || ACCOUNT=""
[[ "$ACCOUNT" =~ ^[0-9]{12}$ ]] || stop "no account in /infra/family-prod; nothing was put"
read -r ID SECRET TOKEN < <(aws sts assume-role --role-arn "arn:aws:iam::${ACCOUNT}:role/FamilyAccountBootstrapRole" \
  --role-session-name family-identity-names --query 'Credentials.[AccessKeyId,SecretAccessKey,SessionToken]' --output text </dev/null) || true
[[ -n "${ID:-}" && -n "${SECRET:-}" && -n "${TOKEN:-}" && "$TOKEN" != None ]] || stop "no session in the production account; nothing was put"

# ask PROMPT: reads one line into `line`, without showing it. The prompt shows only on a terminal.
ask() {
  line=""
  IFS= read -rs -p "$1" line || [[ -n "$line" ]] || stop "nothing could be read: nothing was put"
  echo >&2
}
ask "Addresses that may sign in, separated by spaces (not shown): "
first=$line
ask "The same again: "
second=$line
unset line
[[ "$first" == "$second" ]] || stop "the two were not the same: nothing was put"
unset second
count=$(printf '%s' "$first" | names check) || exit 1
echo "addresses: $count"

# `ses VERB`: the identity's name as JSON on stdin, so that it is in no argument. What Amazon says back may name it, so the
# caller keeps it and never shows it.
ses() (
  export AWS_ACCESS_KEY_ID="$ID" AWS_SECRET_ACCESS_KEY="$SECRET" AWS_SESSION_TOKEN="$TOKEN" AWS_PAGER=""
  unset AWS_PROFILE AWS_DEFAULT_PROFILE # either makes the CLI ignore the session
  verb=$1
  shift
  aws sesv2 "$verb" --region us-west-1 --cli-input-json file:///dev/stdin --output text "$@" 2>&1
)
identity() { printf '{"EmailIdentity":"%s"}' "$address" | ses "$@"; }
# Says "confirmed" or "asked". One that waits to be confirmed is taken away and made again, which is what sends the request anew.
confirm() {
  local said
  if said=$(identity get-email-identity --query VerifiedForSendingStatus); then
    case $said in
      True) echo confirmed; return 0 ;;
      False) said=$(identity delete-email-identity) || return 1 ;;
      *) return 1 ;;
    esac
  else
    [[ $said == *"(NotFoundException)"* ]] || return 1
  fi
  said=$(identity create-email-identity) || return 1
  echo asked
}
set -f
IFS=' '
addresses=($first)
unset IFS
set +f
confirmed=0 asked=0 failed=0
for address in "${addresses[@]}"; do
  case $(confirm || true) in
    confirmed) confirmed=$((confirmed + 1)) ;;
    asked) asked=$((asked + 1)) ;;
    *) failed=$((failed + 1)) ;;
  esac
done
unset addresses address
echo "Amazon: $confirmed of $count confirmed, $asked asked for$( ((failed == 0)) || echo ", $failed failed")"
((failed == 0)) || stop "Amazon did not do all of it: nothing was put, run this again"

began=$(date -u +%Y-%m-%dT%H:%M:%SZ)
quiet "nothing was put, run this again when that has ended"
unsure="$WORKER may or may not have the new list. Run this again"
stored=$(printf '%s' "$first" | names put | call) || stop "$unsure"
printf '%s' "$stored" | answer put >/dev/null || stop "$unsure"
quiet "$NAME was $done_word, but it may be lost: run this again when that has ended" "$began"
echo "$WORKER's $NAME was $done_word"
echo "the service's /health says named: $count once it has taken it"
