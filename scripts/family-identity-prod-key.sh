#!/usr/bin/env bash
# Makes the signing key of the AWS federation issuer of Family's production identity service and puts it into the Worker
# `family-identity` as the secret AWS_FEDERATION_SIGNING_KEYS, once. Run it on a jumpbox, after the first release has deployed
# code (README.md, "Family production's key service"), with these in the environment:
#   CLOUDFLARE_API_TOKEN    a token that may list and set that Worker's secrets
#   CLOUDFLARE_ACCOUNT_ID   the Worker's account
# The key goes from the process that makes it to curl's stdin. It is stored nowhere else, so nobody can read it back. If the
# Worker has the secret, or if that can't be told, nothing is made.
set +x
set -euo pipefail

[[ $# -eq 0 ]] || { echo "usage: scripts/family-identity-prod-key.sh" >&2; exit 2; }
[[ ${CLOUDFLARE_API_TOKEN:-} =~ ^[A-Za-z0-9_-]+$ ]] || { echo "Set CLOUDFLARE_API_TOKEN; nothing was made" >&2; exit 1; }
[[ ${CLOUDFLARE_ACCOUNT_ID:-} =~ ^[0-9a-f]{32}$ ]] || { echo "Set CLOUDFLARE_ACCOUNT_ID (32 hex digits); nothing was made" >&2; exit 1; }
export CLOUDFLARE_API_TOKEN CLOUDFLARE_ACCOUNT_ID

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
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
    const lines = [`header = ${quoted(`Authorization: Bearer ${process.env.CLOUDFLARE_API_TOKEN}`)}`];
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
