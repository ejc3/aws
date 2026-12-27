#!/usr/bin/env bash
# Puts the addresses that may sign in to Family production's key service into the Worker `family-identity`, as the secret
# SIGN_IN_NAMES: the addresses with one space between each. Run it on a jumpbox, in the applied checkout (README.md, "Family
# production's key service"):
#   family-identity-prod-names.sh          asks for the list and puts it
#   family-identity-prod-names.sh forget   forgets this machine's record of the list (after a trial, or if your address changed)
# This machine records how many addresses were put and a salted hash of yours, never an address. A list without yours is not put,
# and before a list replaces one, both counts are shown and `yes` has to be typed.
# It asks for the whole list on one line, separated by spaces, twice, without showing it. The list replaces the one that is there,
# in lower case, which is how the service reads an address and mails it. Then each address that production's account has not
# confirmed with Amazon is asked to confirm; no other identity there is touched. It uses the Worker's own deploy token, which it
# reads from Terraform's state. The addresses go through pipes and this shell's own variables: never an argument, a file or the
# screen. Only how many there are is printed. A running or queued release of the service is waited for, up to 15 minutes. If
# GitHub doesn't answer about releases, it goes on only when `put-anyway` is typed. If what is there can't be told, nothing is put.
{ set +x; } 2>/dev/null
set -euo pipefail
set +a

[[ $# -eq 0 || ( $# -eq 1 && $1 == forget ) ]] || { echo "usage: scripts/family-identity-prod-names.sh [forget]" >&2; exit 2; }
record="$HOME/.local/state/family-identity-prod-names"
if [[ ${1:-} == forget ]]; then
  rm -f -- "$record"
  echo "this machine's record of the list is forgotten; the list itself is as it was"
  exit 0
fi
# A name that the caller had exported would hand its new value to every program below.
unset first second own line said hashes was salt mine addresses address count listed state stored seen began anyway_typed ACCOUNT ID SECRET TOKEN cf_token cf_account CLOUDFLARE_API_TOKEN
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

# A secret that the Worker is given while a release uploads can be lost as that release goes live. `look` sets `seen` to what
# GitHub says: busy, a release is running or queued, or with a time given has ended since it; quiet; or unknown. Asked for by
# state, since a run that somebody starts again keeps its old place in the list; for the same reason ended ones are read back 32
# days, past what GitHub lets anybody start again.
OLDEST=$(date -u -d "32 days ago" +%Y-%m-%dT%H:%M:%SZ)
runs="repos/dolphin-labs-hq/dolphin-labs/actions/workflows/deploy-family-identity-prod.yml/runs"
look() {
  local state n many last page answered=1
  seen=unknown
  for state in in_progress queued waiting pending requested; do
    n=$(gh api "$runs?status=$state&per_page=1" --jq .total_count </dev/null) && [[ "$n" =~ ^[0-9]+$ ]] || { answered=0; continue; }
    [[ "$n" == 0 ]] || { seen=busy; return 0; }
  done
  ((answered)) || return 0
  [[ $# == 1 ]] || { seen=quiet; return 0; }
  for ((page = 1; page <= 50; page++)); do
    n="" many="" last=""
    read -r n many last < <(gh api "$runs?per_page=100&page=$page" \
      --jq "[([.workflow_runs[] | select(.updated_at >= \"$1\")] | length), (.workflow_runs | length), (.workflow_runs[-1].created_at // \"none\")] | map(tostring) | join(\" \")" </dev/null) || true
    [[ "$n" =~ ^[0-9]+$ && "$many" =~ ^[0-9]+$ && -n "$last" ]] || return 0
    [[ "$n" == 0 ]] || { seen=busy; return 0; }
    [[ "$many" == 100 && ! "$last" < "$OLDEST" ]] || { seen=quiet; return 0; }
  done
}

# ask PROMPT: reads one line into `line`, without showing it. The prompt shows only on a terminal.
ask() {
  line=""
  IFS= read -rs -p "$1" line || [[ -n "$line" ]] || stop "nothing could be read: nothing was put"
  echo >&2
}

# Returns when no release is running or queued, and leaves in `began` when that was looked. If GitHub doesn't answer, returns
# only once the word has been typed.
anyway_typed=""
wait_for_quiet() {
  local i
  for ((i = 0; ; i++)); do
    began=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    look
    case $seen in
      quiet) return 0 ;;
      unknown)
        [[ -z "$anyway_typed" ]] || return 0
        echo "GitHub didn't say whether the key service is being released. If it is, the list may get lost: the service's /health" >&2
        echo "shows whether it has it (named: N, the number you type); if it doesn't, run this again." >&2
        ask "To go on all the same, type put-anyway: "
        [[ "$line" == put-anyway ]] || stop "put-anyway was not typed: nothing was put"
        anyway_typed=1
        return 0
        ;;
    esac
    ((i < 15)) || stop "the key service is still being released after 15 minutes: nothing was put, run this again when that has ended"
    ((i)) || echo "the key service is being released: waiting for it, up to 15 minutes" >&2
    sleep 60
  done
}

# Reads the list on stdin. `check`: says how many addresses it has, or which rule one breaks, by its place and never by itself.
# `lower`: the list in lower case, one space between. `list` and `put`: write a curl config, the headers and for `put` the body, to stdout, which is always a pipe to curl.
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
          // as the service reads an address (dolphin-labs, services/identity): one it cannot read shuts the whole list
          const atom = "[a-z0-9!#$%&\x27*+/=?^_\x60{|}~-]+";
          if (!new RegExp(`^${atom}(\\.${atom})*$`, "i").test(parts[0])) bad("has a part before the @ that the service does not take");
          if (parts[0].length > 64 || domain.length > 189 || address.length > 254) bad("is too long");
          let host = "";
          try { host = new URL(`http://${domain}`).hostname; } catch {}
          if (host !== domain || !/^([a-z0-9-]+\.)+(?!\d+$)[a-z0-9-]{1,63}$/.test(domain)) bad("has a domain that the service does not take");
          if (domain.endsWith(".invalid")) bad("is at a domain ending .invalid");
          if (`.${domain}`.endsWith(".family-smoke.dolphin-labs.dev")) bad("is at the domain of the checks");
          if (seen.has(address.toLowerCase())) bad("is there twice");
          seen.add(address.toLowerCase());
        });
        return console.log(list.length);
      }
      if (what === "lower") return process.stdout.write(list.join(" ").toLowerCase());
      const quoted = (v) => `"${v.replaceAll("\\", "\\\\").replaceAll("\"", "\\\"")}"`;
      const lines = [`header = ${quoted("Authorization: Bearer " + process.env.CLOUDFLARE_API_TOKEN)}`];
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

wait_for_quiet
unclear="could not tell whether $WORKER has $NAME; nothing was put"
listed=$(names list </dev/null | call) || stop "$unclear"
state=$(printf '%s' "$listed" | answer list) || stop "$unclear. Has the first release deployed code, and may the token read the Worker's secrets?"
case $state in
  absent) done_word=set ;;
  there) done_word=replaced ;;
  *) stop "$unclear" ;;
esac

ask "Addresses that may sign in, separated by spaces (not shown): "
first=$line
ask "The same again: "
second=$line
unset line
[[ "$first" == "$second" ]] || stop "the two were not the same: nothing was put"
unset second
count=$(printf '%s' "$first" | names check) || exit 1
first=$(printf '%s' "$first" | names lower)
echo "addresses: $count"

# The person who types has to be on the list. The first household takes the only place, so theirs goes up alone first.
hashed() {
  node -e '
    const { createHash } = require("node:crypto");
    let input = "";
    process.stdin.on("data", (d) => (input += d)).on("end", () => {
      for (const a of input.split(" ").filter(Boolean)) console.log(createHash("sha256").update(process.argv[1] + a).digest("hex"));
    });
  ' -- "$1"
}
again_forget='if that was a trial, or your address has changed, run `scripts/family-identity-prod-names.sh forget` first'
if [[ -e "$record" ]]; then
  was="" salt="" mine=""
  read -r was salt mine <"$record" || true
  [[ $was =~ ^[0-9]+$ && $salt =~ ^[0-9a-f]{32}$ && $mine =~ ^[0-9a-f]{64}$ ]] || stop "this machine's record of the list can't be read: nothing was put; $again_forget"
  hashes=$(printf '%s' "$first" | hashed "$salt") || stop "the list could not be compared with the record: nothing was put"
  [[ $'\n'"$hashes"$'\n' == *$'\n'"$mine"$'\n'* ]] || stop "your own address is not on this list: nothing was put; $again_forget"
  echo "on the list now: $was; after this: $count"
  ask "Type yes to put it: "
  [[ "$line" == yes ]] || stop "yes was not typed: nothing was put"
else
  if ((count == 1)); then
    own=$first
  else
    ask "Your own address, the one you sign in with (not shown): "
    own=$(printf '%s' "$line" | names lower)
    [[ -n "$own" && "$own" != *" "* && " $first " == *" $own "* ]] || stop "your own address is not on this list: nothing was put"
  fi
  if [[ $state != absent ]]; then
    echo "on the list now: not recorded on this machine; after this: $count"
    ask "Type yes to put it: "
    [[ "$line" == yes ]] || stop "yes was not typed: nothing was put"
  elif ((count > 1)); then
    echo "Whoever on this list makes a household first takes the only place, for good."
    ask "Type yes to put it: "
    [[ "$line" == yes ]] || stop "yes was not typed: nothing was put"
  fi
  salt=$(node -e 'process.stdout.write(require("node:crypto").randomBytes(16).toString("hex"))') && mine=$(printf '%s' "$own" | hashed "$salt") ||
    stop "no record could be made: nothing was put"
  unset own
fi
unset line hashes

wait_for_quiet
unsure="$WORKER may or may not have the new list. Run this again"
stored=$(printf '%s' "$first" | names put | call) || stop "$unsure"
printf '%s' "$stored" | answer put >/dev/null || stop "$unsure"
(umask 077 && mkdir -p "${record%/*}" && printf '%s %s %s\n' "$count" "$salt" "$mine" >"$record") ||
  echo "this machine could not record the list: the next run asks for your address again" >&2
look "$began"
after=$seen
echo "$WORKER's $NAME was $done_word"
echo "the service's /health says named: $count once it has taken it"

# The list is put: from here on nothing takes it back. Amazon is asked next.
# `ses VERB`: the identity's name on stdin, so that it is in no argument. (The CLI reads one option's value from there; it does
# not read the whole of --cli-input-json from a pipe.) What Amazon says back may name it, so the caller keeps it and never shows it.
ses() (
  export AWS_ACCESS_KEY_ID="$ID" AWS_SECRET_ACCESS_KEY="$SECRET" AWS_SESSION_TOKEN="$TOKEN" AWS_PAGER=""
  # No settings file of the caller's: one can have the CLI keep what it sends (cli_history). The session needs none.
  export AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null
  unset AWS_PROFILE AWS_DEFAULT_PROFILE # either makes the CLI ignore the session
  verb=$1
  shift
  aws sesv2 "$verb" --region us-west-1 --email-identity file:///dev/stdin --output text "$@" 2>&1
)
identity() { printf '%s' "$address" | ses "$@"; }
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
ACCOUNT=$(aws ssm get-parameter --region us-west-1 --name /infra/family-prod --query Parameter.Value --output text </dev/null | jq -r .account_id) || ACCOUNT=""
if [[ "$ACCOUNT" =~ ^[0-9]{12}$ ]]; then
  read -r ID SECRET TOKEN < <(aws sts assume-role --role-arn "arn:aws:iam::${ACCOUNT}:role/FamilyAccountBootstrapRole" \
    --role-session-name family-identity-names --query 'Credentials.[AccessKeyId,SecretAccessKey,SessionToken]' --output text </dev/null) || true
fi
if [[ -n "${ID:-}" && -n "${SECRET:-}" && -n "${TOKEN:-}" && "$TOKEN" != None ]]; then
  for address in "${addresses[@]}"; do
    case $(confirm || true) in
      confirmed) confirmed=$((confirmed + 1)) ;;
      asked) asked=$((asked + 1)) ;;
      *) failed=$((failed + 1)) ;;
    esac
  done
else
  echo "no session in the production account" >&2
  failed=$count
fi
unset addresses address
echo "Amazon: $confirmed of $count confirmed, $asked asked for"

ok=1
case $after in
  quiet) echo "The list is in place." ;;
  busy) ok=0; echo "A release ran meanwhile and the list may be lost: run this again when it has ended." >&2 ;;
  *)
    if [[ -n "$anyway_typed" ]]; then
      echo "The list was put, but it may get lost: look that /health says named: $count, and run this again if it does not."
    else
      ok=0
      echo "GitHub didn't say whether a release ran meanwhile, so the list may be lost: run this again." >&2
    fi
    ;;
esac
((failed == 0)) || { ok=0; echo "Amazon: $failed failed, run this again." >&2; }
((ok)) || exit 1
