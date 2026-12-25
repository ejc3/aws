#!/usr/bin/env bash
# Gives the Worker `family-identity` the secrets APP_TOKEN_KEY (`kid:seedhex:publichex`) and COPIES_SIGNING_KEY (`kid:seedhex`,
# an Ed25519 seed), once, and keeps a spare copies-signing key, which goes into the Worker only after a restore. Run it on a
# jumpbox, in the applied checkout, before the releases of the stages `keys` and `copies` (README.md, "Family production's key
# service").
#   family-identity-prod-secrets.sh              makes them
#   family-identity-prod-secrets.sh start-over   takes the Worker's two secrets away again, only while the stage `keys` has not
#                                                been released, and says the command that drops the spare
# The Worker's two secrets go through this shell and pipes to curl's stdin, and are stored nowhere else. The spare goes to the
# AWS CLI's stdin, into the secret family-production/identity-spare-keys as {"next":["kid:seedhex"]}. Only public halves are
# printed: keep them, the restore program needs them. If the Worker has either secret, if the store of the spare has a value,
# if a release is running, or if any of that can't be told, nothing is made. The spare is stored with no AWS configuration or
# credentials file read, so that no setting there records it.
{ set +x; } 2>/dev/null
set +a
set -euo pipefail

[[ $# -eq 0 || ( $# -eq 1 && $1 == start-over ) ]] || { echo "usage: scripts/family-identity-prod-secrets.sh [start-over]" >&2; exit 2; }
mode=${1:-make}
undone="nothing was made"
[[ $mode == make ]] || undone="nothing was taken away"
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# a name that the caller had exported would hand its new value to every program below
unset CLOUDFLARE_API_TOKEN token account state versions typed drawn app_key copies_key spare_key app_public copies_public spare_public
stop() { echo "$1" >&2; exit 1; }

WORKER=family-identity
STORE=family-production/identity-spare-keys
RUNS=repos/dolphin-labs-hq/dolphin-labs/actions/workflows/deploy-family-identity-prod.yml/runs

# A secret that the Worker is given while a release uploads can be lost as that release goes live.
quiet() {
  local state n
  for state in requested waiting pending queued in_progress; do
    n=$(gh api "$RUNS?status=$state&per_page=1" --jq .total_count) && [[ "$n" == 0 ]] || return 1
  done
}
busy="a release (deploy-family-identity-prod.yml) is queued or running, or GitHub didn't say whether one is"
quiet || stop "$busy; $undone. Run this again when it has ended"

held() { (cd "$here/.." && terraform output -raw "$1"); }
token=$(held family_prod_identity_deploy_token) && account=$(held family_prod_identity_account_id) ||
  stop "Terraform has no deploy token to give: apply the first switch in this checkout; $undone"
[[ $token =~ ^[A-Za-z0-9_-]+$ && $account =~ ^[0-9a-f]{32}$ ]] || stop "what Terraform gave is no token and account id; $undone"
url="https://api.cloudflare.com/client/v4/accounts/$account/workers/scripts/$WORKER/secrets"

# config list | config put NAME (the value on stdin) | config delete. Writes a curl config, the headers, the method and for
# `put` the body, to stdout, which is always a pipe to curl.
config() {
  CLOUDFLARE_API_TOKEN=$token node -e '
    const [what, name] = process.argv.slice(1);
    const quoted = (v) => `"${v.replaceAll("\\", "\\\\").replaceAll("\"", "\\\"")}"`;
    const lines = [`header = ${quoted(`Authorization: Bearer ${process.env.CLOUDFLARE_API_TOKEN}`)}`];
    if (what === "delete") lines.push(`request = "DELETE"`);
    if (what === "put") {
      const text = require("node:fs").readFileSync(0, "utf8");
      lines.push(`header = "Content-Type: application/json"`, `request = "PUT"`);
      lines.push(`data-raw = ${quoted(JSON.stringify({ name, text, type: "secret_text" }))}`);
    }
    process.stdout.write(lines.join("\n") + "\n");
  ' -- "$@"
}
# send [URL]
send() { curl -q --proto '=https' --max-time 30 --silent --show-error --config - "${1:-$url}"; }

# Reads an answer of the API on stdin. `list`: says "absent" if the Worker has neither secret, else which it has.
# `put NAME`: says "stored". `delete`: says "deleted". `stage`, on the Worker's settings: says "before-keys" if the released
# service has no AWS_KMS_ setting, "keys" if it has one. Anything else is a failure.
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
      if (what === "delete") return console.log("deleted");
      if (what === "stage") {
        const bindings = a.result?.bindings;
        if (!Array.isArray(bindings) || !bindings.every((b) => typeof b?.name === "string" && typeof b?.type === "string")) process.exit(1);
        // what every release of the service sets: without it, this is not a list to go by
        if (!bindings.some((b) => b.name === "AWS_FEDERATION_ISSUER")) process.exit(1);
        return console.log(bindings.some((b) => b.name.startsWith("AWS_KMS_")) ? "keys" : "before-keys");
      }
      if (what === "put") return a.result?.name === name ? console.log("stored") : process.exit(1);
      if (!Array.isArray(a.result) || !a.result.every((s) => typeof s?.name === "string")) process.exit(1);
      const there = a.result.map((s) => s.name).filter((n) => n === "APP_TOKEN_KEY" || n === "COPIES_SIGNING_KEY");
      console.log(there.length ? there.join(" and ") : "absent");
    });
  ' -- "$@"
}

again='run `scripts/family-identity-prod-secrets.sh start-over`, then run this again'

# Sets `state`: "absent", or which of the two secrets the Worker has.
on_worker() {
  local listed unclear="could not tell whether $WORKER has APP_TOKEN_KEY or COPIES_SIGNING_KEY; $undone"
  listed=$(config list | send) || stop "$unclear"
  state=$(printf '%s' "$listed" | answer list) || stop "$unclear. Has the first release deployed code, and may the token read the Worker's secrets?"
}
# Sets `versions`: how many values the store of the spare has.
in_store() {
  versions=$(aws secretsmanager describe-secret --region us-west-1 --secret-id "$STORE" \
    --query 'length(keys(VersionIdsToStages || `{}`))' --output text) && [[ $versions =~ ^[0-9]+$ ]] ||
    stop "could not tell whether $STORE has a value; $undone. Is the first switch applied in this checkout?"
}
since() { date -u -d "1 minute ago" +%Y-%m-%dT%H:%M:%SZ; } # GitHub's clock and this one may differ
# no release since the time given, and none now
still() {
  local moved
  moved=$(gh api "$RUNS?per_page=100" --paginate --jq ".workflow_runs[] | select(.updated_at >= \"$1\") | .id") && [[ -z $moved ]] && quiet
}

# The released service must be at a stage before `keys`: from that one on there are keys and people that hang on these.
before_keys() {
  local settings stage unclear="could not tell from the live $WORKER which stage is released; nothing was taken away"
  settings=$(config list | send "${url%/secrets}/settings") || stop "$unclear"
  stage=$(printf '%s' "$settings" | answer stage) || stop "$unclear"
  [[ $stage == before-keys ]] || stop "the stage \`keys\` has been released (the live $WORKER has AWS_KMS_ settings); nothing was taken away"
}

if [[ $mode == start-over ]]; then
  before_keys
  on_worker
  in_store
  drop="aws secretsmanager delete-secret --region us-west-1 --secret-id $STORE --force-delete-without-recovery"
  if [[ $state != absent ]]; then
    echo "This takes $state away from $WORKER. Only do it while nothing has been signed with these keys."
    printf 'Type "start-over %s" to go on: ' "$WORKER"
    typed=
    read -r typed || true
    [[ $typed == "start-over $WORKER" ]] || stop "not confirmed; nothing was taken away"
    # the question may have waited long
    quiet || stop "$busy; nothing was taken away. Run this again when it has ended"
    before_keys
    began=$(since)
    for name in APP_TOKEN_KEY COPIES_SIGNING_KEY; do
      [[ " $state " == *" $name "* ]] || continue
      gone=$(config delete | send "$url/$name") && printf '%s' "$gone" | answer delete >/dev/null ||
        stop "$WORKER may or may not still have $name. Run this again"
    done
    on_worker
    [[ $state == absent ]] || stop "$WORKER still has $state. Run this again"
    still "$began" || stop "a release ran meanwhile, or GitHub didn't say whether one did. Once it has ended, run this again"
  fi
  echo "$WORKER has neither APP_TOKEN_KEY nor COPIES_SIGNING_KEY"
  if [[ $versions == 0 ]]; then
    echo "$STORE has no value"
  else
    echo "$STORE still has the spare. Its value can't be dropped alone. Delete the secret, apply again in this checkout, then make the keys:"
    echo "  $drop"
  fi
  exit 0
fi

on_worker
[[ $state == absent ]] || stop "$WORKER already has $state; nothing was made. To start over, $again"
in_store
[[ $versions == 0 ]] || stop "$STORE already has a value; nothing was made. To start over, $again"

# The spare goes to an AWS CLI that reads no configuration or credentials file. Try that the credentials still work so.
bare_aws() { AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null aws "$@"; }
bare_aws sts get-caller-identity --region us-west-1 --query Account --output text </dev/null >/dev/null ||
  stop "the AWS CLI has no working credentials without its configuration and credentials files, which the spare is stored without; nothing was made"

# The keys and their public halves, a line each. The first word after -- keeps the imported file from taking itself for the
# program that was started.
drawn=$(node --input-type=module -e '
  import { randomBytes } from "node:crypto";
  import { pathToFileURL } from "node:url";
  const { publicHalf } = await import(pathToFileURL(process.argv[2]).href);
  const kids = [`family-prod-app-${new Date().toISOString().slice(0, 10)}`, "family-prod-copies-1", "family-prod-copies-2"];
  const keys = kids.map((kid) => `${kid}:${randomBytes(32).toString("hex")}`);
  const halves = keys.map(publicHalf);
  keys[0] += `:${halves[0].split(":")[1]}`;
  process.stdout.write([...keys, ...halves].join("\n") + "\n");
' -- draw "$here/family-identity-stage-key.mjs") || stop "no keys could be made; nothing was made"
{
  read -r app_key && read -r copies_key && read -r spare_key &&
    read -r app_public && read -r copies_public && read -r spare_public
} < <(printf '%s\n' "$drawn") || stop "no keys could be made; nothing was made"
unset drawn
h='[0-9a-f]{64}'
[[ $app_key =~ ^family-prod-app-[0-9-]{10}:$h:$h$ && $copies_key =~ ^family-prod-copies-1:$h$ && $spare_key =~ ^family-prod-copies-2:$h$ &&
  $app_public =~ ^family-prod-app-[0-9-]{10}:$h$ && $copies_public =~ ^family-prod-copies-1:$h$ && $spare_public =~ ^family-prod-copies-2:$h$ ]] ||
  stop "what was made is not three keys; nothing was made"

began=$(since)

# The spare first: without it the Worker is given nothing. The token is a name and no secret: of two runs at once, AWS refuses
# the second one's value.
printf '{"next":["%s"]}' "$spare_key" | bare_aws secretsmanager put-secret-value --region us-west-1 --secret-id "$STORE" \
  --client-request-token family-production-identity-spare-keys-first --secret-string file:///dev/stdin --query Name --output text >/dev/null ||
  stop "$STORE may or may not have the spare key; nothing was put into the Worker. Run this again: it says if the store has a value"

# put NAME VALUE
put() {
  local stored unsure="$WORKER may or may not have $1, and $STORE has the spare key. To start over, $again"
  stored=$(printf '%s' "$2" | config put "$1" | send) || stop "$unsure"
  printf '%s' "$stored" | answer put "$1" >/dev/null || stop "$unsure"
}
put APP_TOKEN_KEY "$app_key"
put COPIES_SIGNING_KEY "$copies_key"

still "$began" ||
  stop "a release ran meanwhile, or GitHub didn't say whether one did, so the Worker may not have the secrets. Once it has ended, $again"

echo "$WORKER now has APP_TOKEN_KEY and COPIES_SIGNING_KEY, and $STORE has the spare copies-signing key"
echo "The public halves, to keep for the restore program (no secrets):"
echo "  APP_TOKEN_KEY           $app_public"
echo "  COPIES_SIGNING_KEY      $copies_public"
echo "  the spare, for after a restore  $spare_public"
