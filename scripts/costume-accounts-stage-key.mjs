// Makes the two signing keys of Costume Party's accounts on staging and stores them in Secrets Manager, once:
//   node scripts/costume-accounts-stage-key.mjs
// and beside them, whenever there is a new one, the secret of Costume's Google web client on staging, which it reads from stdin:
//   read -rs S && printf %s "$S" | node scripts/costume-accounts-stage-key.mjs google; unset S
// and, once dolphin-labs' deploy check lets the Worker hold them, the two secrets of signing in inside the app, once:
//   node scripts/costume-accounts-stage-key.mjs sign-in
// and, once, one made-up address whose code the service shows, which our own agents get to read:
//   node scripts/costume-accounts-stage-key.mjs review
// and, whenever one of them changes, the whole list of the addresses that Apple gave our test people, which it reads from stdin:
//   read -rs A && printf %s "$A" | node scripts/costume-accounts-stage-key.mjs testers; unset A
// and the one real person who may sign in, the owner, whose address it reads from people/addresses:
//   node scripts/costume-accounts-stage-key.mjs owner
// Run it on the primary jumpbox, after the apply that makes the container (README, "Costume Party's accounts on staging").
// The first signs one thing, the service's tokens to AWS STS (costume-accounts-stage-keys.tf). The second signs its app tokens, which
// tell Costume's server who is asking. Both are Costume's own: nothing of Family's accepts them, and the loader refuses Family's here.
// They go from this process to the AWS CLI's stdin and are never on a command line, in a file or printed. A container with a value is
// left alone, except that `google` puts Google's secret beside its two keys, or in place of the one before, `testers` and `owner` theirs likewise,
// `sign-in` adds its two, and `review` its address, once.
// `sign-in` never replaces them: another key or secret would sign out everybody who is signed in with the app.
import { randomBytes, randomInt, webcrypto } from "node:crypto";
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { aws } from "./family-identity-stage-key.mjs";

export const CONTAINER = "workers-stage/costume-accounts";
/** Where our own agents read the shown address (costume-accounts-stage.tf). */
export const AGENTS = "workers-stage-agents/costume-accounts-review";
const AT = ["--region", "us-west-1", "--secret-id", CONTAINER];

// Secrets Manager stores a second value under one token only if it is the same value, so of two runs at once the later is refused.
const FIRST = "costume-accounts-stage-first-signing-keys";
// Label of a staged value before AWSCURRENT moves to it atomically from the version that was read.
const NEXT = "COSTUME_ACCOUNTS_NEXT";

async function signingKey(kid) {
  const pair = await webcrypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, true, ["sign", "verify"]);
  const { kty, crv, x, y, d } = await webcrypto.subtle.exportKey("jwk", pair.privateKey);
  return JSON.stringify([{ kid, jwk: { kty, crv, x, y, d } }]);
}
const today = () => new Date().toISOString().slice(0, 10);

/** The container's value, in the service's formats (dolphin-labs services/identity/src/provider-keys.ts and src/token.ts). */
export async function newValue() {
  const kid = `costume-stage-${today()}`;
  return JSON.stringify({
    AWS_FEDERATION_SIGNING_KEYS: await signingKey(kid),
    APP_TOKEN_KEY: `${kid}:${randomBytes(32).toString("hex")}`,
  });
}

/** Stores new keys unless there are some, or unless AWS did not plainly say there are none. Returns what to say. */
export async function make(run = aws) {
  const held = run(["describe-secret", ...AT, "--query", "length(keys(VersionIdsToStages || `{}`))", "--output", "text"]);
  if (held.status !== 0) throw new Error(`could not read ${CONTAINER}: ${held.stderr.trim()}`);
  if (held.stdout.trim() !== "0") return `${CONTAINER} already has a value; nothing was made`;
  const put = run(["put-secret-value", ...AT, "--client-request-token", FIRST, "--secret-string", "file:///dev/stdin", "--query", "Name", "--output", "text"], await newValue());
  if (put.status !== 0) throw new Error(`could not store the keys: ${put.stderr.trim()}`);
  return `${CONTAINER}: two new signing keys are stored. Next: scripts/workers-stage-secrets.sh costume-accounts`;
}

/** What the container holds now, and its version id, which must have Costume's two keys. */
function heldKeys(run) {
  const held = run(["get-secret-value", ...AT, "--query", "[VersionId, SecretString]", "--output", "json"]);
  if (held.status !== 0) throw new Error(`could not read ${CONTAINER}: ${held.stderr.trim()}`);
  let version;
  let value;
  try {
    let raw;
    [version, raw] = JSON.parse(held.stdout);
    value = JSON.parse(raw);
  } catch {
    value = null; // the parser's own message would quote the value
  }
  if (typeof version !== "string" || !version || typeof value?.AWS_FEDERATION_SIGNING_KEYS !== "string" || typeof value.APP_TOKEN_KEY !== "string")
    throw new Error(`${CONTAINER} does not hold Costume's two keys; make them first`);
  return { version, value };
}

/**
 * Stores `next` under a staging label and moves AWSCURRENT only if it is still on `read`, which Secrets Manager checks
 * and performs in one step: of two overlapping runs (`sign-in` and `google`, or two of either), the later is refused and
 * never overwrites the earlier write.
 */
function save(run, read, next, what) {
  const put = run(
    ["put-secret-value", ...AT, "--version-stages", NEXT, "--secret-string", "file:///dev/stdin", "--query", "VersionId", "--output", "text"],
    JSON.stringify(next),
  );
  if (put.status !== 0) throw new Error(`could not store ${what}: ${put.stderr.trim()}`);
  const moved = put.stdout.trim();
  if (!moved) throw new Error(`could not store ${what}: Secrets Manager returned no version id`);
  const current = run(["update-secret-version-stage", ...AT, "--version-stage", "AWSCURRENT", "--move-to-version-id", moved, "--remove-from-version-id", read]);
  if (current.status !== 0)
    throw new Error(`${what} is not in use, since ${CONTAINER} could not be changed, or was changed by somebody else meanwhile. Run this again: ${current.stderr.trim()}`);
}

/**
 * Adds what the service's sign-in for the app needs (dolphin-labs services/identity/src/provider.ts): the key that signs its access
 * tokens, and the secret that its refresh tokens and nonces are made with. Returns what to say.
 */
export async function signIn(run = aws) {
  const { version, value } = heldKeys(run);
  const there = ["OIDC_SIGNING_KEYS", "OIDC_SECRET"].filter((name) => Object.hasOwn(value, name));
  if (there.length === 2) return `${CONTAINER} already holds the sign-in's two secrets; nothing was made`;
  if (there.length) throw new Error(`${CONTAINER} holds ${there[0]} and not the other of the sign-in's two secrets; nothing was made`);
  const more = { OIDC_SIGNING_KEYS: await signingKey(`costume-stage-sign-in-${today()}`), OIDC_SECRET: randomBytes(32).toString("hex") };
  save(run, version, { ...value, ...more }, "the sign-in's secrets");
  return `${CONTAINER}: the sign-in's two secrets are stored beside the two keys. Next: scripts/workers-stage-secrets.sh costume-accounts`;
}

/** Stores the secret of Google's web client beside the two keys, which stay as they are. Returns what to say, never the secret. */
export function google(given, run = aws) {
  const secret = given.trim();
  if (!/^GOCSPX-[A-Za-z0-9_-]{20,64}$/.test(secret)) throw new Error("what came on stdin is not the secret of a Google web client (GOCSPX-...); nothing was stored");
  const { version, value } = heldKeys(run);
  save(run, version, { ...value, GOOGLE_CLIENT_SECRET: secret }, "the secret");
  return `${CONTAINER}: Google's secret is stored beside the two keys. Next: scripts/workers-stage-secrets.sh costume-accounts`;
}

/** Stores the whole list of the test people's addresses beside the keys, in place of the one before. Returns what to say, never an address. */
export function testers(given, run = aws) {
  const all = given.trim().split(/\s+/);
  if (all.length > 12 || new Set(all).size !== all.length || !all.every((a) => /^[a-z0-9._-]{1,64}@privaterelay\.appleid\.com$/.test(a)))
    throw new Error("what came on stdin is not one to twelve different relay addresses of Apple's; nothing was stored");
  const { version, value } = heldKeys(run);
  save(run, version, { ...value, TEST_ADDRESSES: all.join(" ") }, "the addresses");
  return `${CONTAINER}: the test people's addresses are stored, ${all.length} in all. Next: scripts/workers-stage-secrets.sh costume-accounts`;
}

/**
 * Stores the owner's own address beside the keys, as the one real person whom the service lets in and mails. It is read from people/addresses,
 * as the mail role's is (costume-accounts-stage-mail.tf), so the two are the same and nobody types it. Returns what to say, never the address.
 */
export function owner(run = aws) {
  const held = run(["get-secret-value", "--region", "us-west-1", "--secret-id", "people/addresses", "--query", "SecretString", "--output", "text"]);
  if (held.status !== 0) throw new Error(`could not read people/addresses: ${held.stderr.trim()}`);
  let address;
  try {
    address = JSON.parse(held.stdout).owner.toLowerCase();
  } catch {
    address = ""; // the parser's own message would quote the value
  }
  if (!/^[a-z0-9._+-]+@([a-z0-9-]+\.)+[a-z0-9-]+$/.test(address)) throw new Error("people/addresses has no address of the owner's; nothing was stored");
  const { version, value } = heldKeys(run);
  save(run, version, { ...value, PERSON_ADDRESS: address }, "the address");
  return `${CONTAINER}: the owner's address is stored. Next: scripts/workers-stage-secrets.sh costume-accounts`;
}

/**
 * Draws one address at Amazon's mailbox simulator, which is no person's, and stores it beside the keys: the service shows its code to whoever
 * asks, and mails none (dolphin-labs services/identity/src/stage-codes.ts). So nobody types or picks it. Then our agents get it. One that is
 * there stays, and is only given to them again. Returns what to say, never the address.
 */
export function review(run = aws) {
  const { version, value } = heldKeys(run);
  const there = value.REVIEW_ADDRESS;
  if (there !== undefined && (typeof there !== "string" || !/^success\+[a-z0-9]{32}@simulator\.amazonses\.com$/.test(there)))
    throw new Error(`${CONTAINER} has a REVIEW_ADDRESS that wasn't made here; nothing was stored`);
  const letters = "abcdefghijklmnopqrstuvwxyz0123456789";
  const address = there ?? `success+${Array.from({ length: 32 }, () => letters[randomInt(letters.length)]).join("")}@simulator.amazonses.com`;
  if (there === undefined) save(run, version, { ...value, REVIEW_ADDRESS: address }, "the address");
  const told = run(["put-secret-value", "--region", "us-west-1", "--secret-id", AGENTS, "--secret-string", "file:///dev/stdin", "--query", "Name", "--output", "text"], JSON.stringify({ address }));
  if (told.status !== 0) throw new Error(`${CONTAINER} has the shown address, but ${AGENTS} may not. Run this again: ${told.stderr.trim()}`);
  return `${CONTAINER}: the shown address ${there === undefined ? "is stored" : "was there already"}, and ${AGENTS} has it. Next: scripts/workers-stage-secrets.sh costume-accounts`;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const [what, ...more] = process.argv.slice(2);
    const does = { google: () => google(readFileSync(0, "utf8")), "sign-in": () => signIn(), review: () => review(), owner: () => owner(), testers: () => testers(readFileSync(0, "utf8")) };
    if (more.length || (what !== undefined && !Object.hasOwn(does, what))) throw new Error("usage: costume-accounts-stage-key.mjs [google|sign-in|review|owner|testers]");
    console.log(what === undefined ? await make() : await does[what]());
  } catch (error) {
    console.error(error.message);
    process.exit(1);
  }
}
