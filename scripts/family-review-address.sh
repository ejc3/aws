#!/bin/bash
# Puts the address of staging's review account into people/addresses, then makes and loads REVIEW_ADDRESS (README, "The accounts that a
# release's checks sign in as"). On the primary jumpbox, in the applied checkout, by somebody who knows the address:
#
#   scripts/family-review-address.sh          asks for the address twice, and shows neither
#   scripts/family-review-address.sh anew     the same, to replace the address that is there
#
# The address goes from the keyboard into the secret through pipes, and never into an argument, the environment, a file or onto the
# screen. Everything else in people/addresses stays. The id of the made-up household comes from dolphin-labs' web release
# (FAMILY_STAGE_SMOKE_HOUSEHOLD), since the next plan here refuses an address without one. Whatever is wrong, nothing is changed.
set -euo pipefail
{ set +x; } 2>/dev/null
[[ $# == 0 || ( $# == 1 && $1 == anew ) ]] || { echo "usage: family-review-address.sh [anew]" >&2; exit 2; }
ANEW=${1:-}
unset ADDRESS AGAIN OLD NEW # an exported name would hand its new value to every program below
cd "$(dirname "${BASH_SOURCE[0]}")/.."
AT=(--region us-west-1 --secret-id people/addresses)
stop() { echo "$1; nothing was changed" >&2; exit 1; }

RELEASE=$(gh api repos/dolphin-labs-hq/dolphin-labs/contents/.github/workflows/family-deploy-web.yml -H "Accept: application/vnd.github.raw") ||
  stop "could not read dolphin-labs' web release"
HOUSEHOLD=$(sed -nE 's/^ +FAMILY_STAGE_SMOKE_HOUSEHOLD: *([A-Za-z0-9_-]+) *$/\1/p' <<<"$RELEASE" | sort -u)
[[ "$HOUSEHOLD" =~ ^[A-Za-z0-9_-]+$ ]] || stop "dolphin-labs' web release does not name one household as FAMILY_STAGE_SMOKE_HOUSEHOLD"

IFS= read -rsp "The review account's address (not shown): " ADDRESS || true
echo >&2
IFS= read -rsp "Once more: " AGAIN || true
echo >&2
[[ -n "$ADDRESS" && "$ADDRESS" == "$AGAIN" ]] || stop "that was not the same address twice"

OLD=$(aws secretsmanager get-secret-value "${AT[@]}" --query SecretString --output text) || stop "could not read people/addresses"
# What is there with the address in it, or nothing where it is to stay as it is. No reason below holds a value.
NEW=$(printf '%s\n' "$ADDRESS" "$HOUSEHOLD" "$ANEW" "$OLD" | node --input-type=module -e '
  import { readFileSync } from "node:fs";
  const { reviewable } = await import(`file://${process.cwd()}/scripts/family-identity-stage-key.mjs`);
  const stop = (why) => { console.error(`${why}; nothing was changed`); process.exit(1); };
  const [typed, household, anew, ...rest] = readFileSync(0, "utf8").split("\n");
  const object = (v) => v !== null && typeof v === "object" && !Array.isArray(v);
  const address = reviewable(typed) ?? stop("that is no address that the service takes for App Review");
  let all;
  try { all = JSON.parse(rest.join("\n")); } catch { stop("people/addresses holds no JSON"); }
  if (!object(all) || !all.owner || !all.family) stop("people/addresses does not hold what it should: owner and family");
  const had = Object.hasOwn(all, "family_stage_smoke") ? all.family_stage_smoke : {};
  if (!object(had)) stop("family_stage_smoke in people/addresses is no object");
  if ((had.household_id ?? household) !== household)
    stop("people/addresses has another household_id than dolphin-labs web release (FAMILY_STAGE_SMOKE_HOUSEHOLD). Find out which is right first");
  const before = reviewable(had.review_email);
  if (before && before !== address && !anew) stop("another usable address is there already. To replace it, run this with `anew`");
  if (before !== address || had.household_id !== household)
    process.stdout.write(JSON.stringify({ ...all, family_stage_smoke: { ...had, review_email: address, household_id: household } }));
') || exit 1
unset ADDRESS AGAIN OLD

if [[ -n "$NEW" ]]; then
  printf %s "$NEW" | aws secretsmanager put-secret-value "${AT[@]}" --secret-string file:///dev/stdin --query Name --output text ||
    { echo "could not store it, or could not hear that it was stored: run this again" >&2; exit 1; }
else
  echo "people/addresses has this address and household already"
fi
unset NEW
{ node scripts/family-identity-stage-key.mjs review ${ANEW:+anew} && node scripts/family-identity-stage-key.mjs load; } ||
  { echo "the address is in people/addresses, and the service doesn't have it yet. Why is said above; then run this again" >&2; exit 1; }
