#!/usr/bin/env bash
# Makes the signing key of the AWS federation issuer of Family's production identity service and puts it into the Worker
# `family-identity` as the secret AWS_FEDERATION_SIGNING_KEYS, once. Run it on a jumpbox, after the first release has deployed
# code (README.md, "Family production's key service"), in the applied checkout.
#   family-identity-prod-key.sh                  makes the key
#   family-identity-prod-key.sh refused OTHER    checks that the deploy token may neither list OTHER's secrets nor change it
# It uses the Worker's own deploy token, which it reads from Terraform's state: nobody sees or types a token.
# The key goes from the process that makes it to curl's stdin. It is stored nowhere else, and Cloudflare's API doesn't show
# it again. If the Worker has the secret, or if that can't be told, nothing is made.
set +x
set -euo pipefail

usage="usage: scripts/family-identity-prod-key.sh [refused OTHER_WORKER]"
[[ $# -eq 0 || ( $# -eq 2 && $1 == refused && $2 =~ ^[a-z0-9-]+$ && $2 != family-identity ) ]] || { echo "$usage" >&2; exit 2; }
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
held() { (cd "$here/.." && terraform output -raw "$1"); }
CLOUDFLARE_API_TOKEN=$(held family_prod_identity_deploy_token) && CLOUDFLARE_ACCOUNT_ID=$(held family_prod_identity_account_id) ||
  { echo "Terraform has no deploy token to give: apply the first switch in this checkout; nothing was made" >&2; exit 1; }
[[ $CLOUDFLARE_API_TOKEN =~ ^[A-Za-z0-9_-]+$ && $CLOUDFLARE_ACCOUNT_ID =~ ^[0-9a-f]{32}$ ]] ||
  { echo "what Terraform gave is no token and account id; nothing was made" >&2; exit 1; }
export CLOUDFLARE_API_TOKEN CLOUDFLARE_ACCOUNT_ID

WORKER=family-identity
NAME=AWS_FEDERATION_SIGNING_KEYS
url="https://api.cloudflare.com/client/v4/accounts/$CLOUDFLARE_ACCOUNT_ID/workers/scripts/$WORKER/secrets"

# Writes a curl config, the headers and for `put` the body, to stdout, which is always a pipe to curl. The key is made here, in
# the format of the staging key (family-identity-stage-key.mjs), with the production prefix on its kid.
config() {
  node --input-type=module -e '
    import { pathToFileURL } from "node:url";
    const [what, module, name] = process.argv.slice(1);
    const quoted = (v) => `"${v.replaceAll("\\", "\\\\").replaceAll("\"", "\\\"")}"`;
    const lines = [`header = ${quoted("Authorization: Bearer " + process.env.CLOUDFLARE_API_TOKEN)}`];
    if (what === "put") {
      const { newValue } = await import(pathToFileURL(module).href);
      const keys = JSON.parse(JSON.parse(await newValue())[name]);
      for (const key of keys) {
        if (!key.kid.startsWith("family-stage-")) throw new Error("the kid is not the expected one");
        key.kid = key.kid.replace("family-stage-", "family-prod-");
      }
      lines.push(`header = "Content-Type: application/json"`, `request = "PUT"`);
      lines.push(`data-raw = ${quoted(JSON.stringify({ name, text: JSON.stringify(keys), type: "secret_text" }))}`);
    }
    process.stdout.write(lines.join("\n") + "\n");
  ' -- "$1" "$here/family-identity-stage-key.mjs" "$NAME"
}

if [[ $# -eq 2 ]]; then
  other="https://api.cloudflare.com/client/v4/accounts/$CLOUDFLARE_ACCOUNT_ID/workers/scripts/$2"
  status() { config list | curl -q --proto '=https' --max-time 30 --silent --show-error --output /dev/null --write-out '%{http_code}' --config - "$@"; }
  # an empty change: it alters nothing where it is let through
  read_status=$(status "$other/secrets") || { echo "could not ask" >&2; exit 1; }
  write_status=$(status --request PATCH --header 'Content-Type: application/json' --data-raw '{}' "$other/script-settings") || { echo "could not ask" >&2; exit 1; }
  if [[ $read_status =~ ^(401|403)$ && $write_status =~ ^(401|403)$ ]]; then
    echo "refused for $2: listing its secrets ($read_status) and changing it ($write_status)"
    exit 0
  fi
  echo "NOT REFUSED for $2: listing its secrets answered $read_status, changing it $write_status. The token reaches more than its Worker" >&2
  exit 1
fi

call() { config "$1" | curl -q --proto '=https' --max-time 30 --silent --show-error --config - "$url"; }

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

unclear="could not tell whether $WORKER has $NAME; nothing was made"
listed=$(call list) || { echo "$unclear" >&2; exit 1; }
state=$(printf '%s' "$listed" | answer list) || { echo "$unclear. Has the first release deployed code, and may the token read the Worker's secrets?" >&2; exit 1; }
case $state in
  absent) ;;
  there) echo "$WORKER already has $NAME; nothing was made" >&2; exit 1 ;;
  *) echo "$unclear" >&2; exit 1 ;;
esac

unsure="$WORKER may or may not have the key. Run this again: it says if the secret is there"
stored=$(call put) || { echo "$unsure" >&2; exit 1; }
printf '%s' "$stored" | answer put >/dev/null || { echo "$unsure" >&2; exit 1; }
echo "$WORKER now has $NAME, a new signing key"
