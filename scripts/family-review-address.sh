#!/bin/bash
# Puts the address of staging's review account into people/addresses, then makes and loads REVIEW_ADDRESS (README, "The accounts that a
# release's checks sign in as"). On the primary jumpbox, in the applied checkout, by somebody who knows the address:
#
#   scripts/family-review-address.sh          asks for the address twice, and shows neither
#   scripts/family-review-address.sh anew     the same, to replace the address that is there
#
# The address goes from the keyboard into the secret through pipes, and never into an argument, the environment, a file or onto the
# screen. Everything else in people/addresses stays. Up to the moment it is stored, whatever is wrong changes nothing; after it, running
# this again goes on from there.
set -euo pipefail
{ set +xa; } 2>/dev/null # neither shown nor exported, however the caller's shell is set
[[ $# == 0 || ( $# == 1 && $1 == anew ) ]] || { echo "usage: family-review-address.sh [anew]" >&2; exit 2; }
ANEW=${1:-}
unset ADDRESS AGAIN OLD NEW # an exported name would hand its new value to every program below
AT=(--region us-west-1 --secret-id people/addresses)
NEXT=FAMILY_REVIEW_ADDRESS_NEXT
stop() { echo "$1; nothing was changed" >&2; exit 1; }

# first of all, so that nothing typed early is on the screen
IFS= read -rsp "The review account's address (not shown): " ADDRESS || true
echo >&2
IFS= read -rsp "Once more: " AGAIN || true
echo >&2
[[ -n "$ADDRESS" && "$ADDRESS" == "$AGAIN" ]] || stop "that was not the same address twice"
cd "$(dirname "${BASH_SOURCE[0]}")/.."

OLD=$(aws secretsmanager get-secret-value "${AT[@]}" --query '[VersionId, SecretString]' --output json) || stop "could not read people/addresses"
# The version that was read, and in the next line what is there with the address in it: nothing, where it is to stay as it is. No reason
# holds a value.
NEW=$(printf '%s\n' "$ADDRESS" "$ANEW" "$OLD" | node --input-type=module -e '
  import { readFileSync } from "node:fs";
  const { reviewable, second } = await import(`file://${process.cwd()}/scripts/family-identity-stage-key.mjs`);
  const stop = (why) => { console.error(`${why}; nothing was changed`); process.exit(1); };
  const [typed, anew, ...rest] = readFileSync(0, "utf8").split("\n");
  const object = (v) => v !== null && typeof v === "object" && !Array.isArray(v);
  const address = reviewable(typed) ?? stop("that is no address that the service takes for App Review");
  if (!reviewable(second(address))) stop("that address is too long: the service needs a second one, made from it");
  let version;
  let all;
  try {
    let value;
    [version, value] = JSON.parse(rest.join("\n"));
    all = JSON.parse(value);
  } catch { stop("people/addresses holds no JSON"); }
  if (!object(all) || !all.owner || !all.family) stop("people/addresses does not hold what it should: owner and family");
  const had = Object.hasOwn(all, "family_stage_smoke") ? all.family_stage_smoke : {};
  if (!object(had)) stop("family_stage_smoke in people/addresses is no object");
  const before = reviewable(had.review_email);
  if (before && before !== address && !anew) stop("another usable address is there already. To replace it, run this with anew after its name");
  console.log(version);
  if (before !== address) console.log(JSON.stringify({ ...all, family_stage_smoke: { ...had, review_email: address } }));
') || exit 1
unset ADDRESS AGAIN OLD

if [[ "$NEW" == *$'\n'* ]]; then
  # First under a label of its own. It becomes the current one only if the current one is still the one that was read, which Secrets Manager
  # checks and does in one step: whoever has changed another address meanwhile loses nothing.
  STORED=$(printf %s "${NEW#*$'\n'}" | aws secretsmanager put-secret-value "${AT[@]}" --version-stages "$NEXT" --secret-string file:///dev/stdin --query VersionId --output text) ||
    stop "could not store the address"
  aws secretsmanager update-secret-version-stage "${AT[@]}" --version-stage AWSCURRENT --move-to-version-id "$STORED" --remove-from-version-id "${NEW%%$'\n'*}" >/dev/null ||
    { echo "the address may not be in use: somebody else changed people/addresses meanwhile, or there was no answer. Run this again" >&2; exit 1; }
  echo "the address is in people/addresses"
else
  echo "people/addresses has this address already"
fi
unset NEW
# `anew` whatever this was asked with: the service gets what people/addresses has now, also where an older one was made before
{ node scripts/family-identity-stage-key.mjs review anew && node scripts/family-identity-stage-key.mjs load; } ||
  { echo "the address is in people/addresses, and the service doesn't have it yet. Why is said above; then run this again" >&2; exit 1; }
