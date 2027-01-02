// Makes the two signing keys of Lights' accounts on staging and two made-up people, and stores them in Secrets Manager, once:
//   node scripts/lights-accounts-stage-key.mjs
// and beside them, whenever the list changes, the addresses that test people have from Apple (Hide My Email), read from stdin:
//   read -rs A && printf %s "$A" | node scripts/lights-accounts-stage-key.mjs testers; unset A
// and once, one made-up address whose code the service shows, which our own agents get to read:
//   node scripts/lights-accounts-stage-key.mjs review
// and once, the two secrets of the service's sign-in page:
//   node scripts/lights-accounts-stage-key.mjs sign-in
// It also prints the public half, and nothing else, of the key that Lights' staging site signs with, which Terraform makes:
//   node scripts/lights-accounts-stage-key.mjs site-public
// Run it on the primary jumpbox (README, "Lights' accounts on staging"). The container is in the Dolphin account, where dolphin-aws made it
// empty (its lights-accounts-stage.tf), and is reached there as scripts/workers-stage-secrets.sh does.
// The first key signs one thing, the service's tokens to AWS STS. The second signs its app tokens, which tell Lights' site who is asking.
// The two people are for the checks: each has an address where no mail can come, and one code that never changes. All are named
// `lights-stage-...`, nothing of Family's or Costume Party's accepts them, and the loader refuses theirs here.
// Everything goes from this process to the AWS CLI's stdin, and the account's session to its environment. None of it is ever on a command
// line, in a file or printed. A container with a value is left alone, but that `testers` puts its list beside the rest, or in place of the
// one before, and `review` its address beside the rest, once. Lights' key at Apple is not in it: the loader reads that where it is kept (lights-apple-key.tf).
import { spawnSync } from "node:child_process";
import { randomBytes, randomInt, webcrypto } from "node:crypto";
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { publicHalf, aws as secretsManager } from "./family-identity-stage-key.mjs";

export const CONTAINER = "workers-stage/lights-accounts";
const AT = ["--region", "us-west-1", "--secret-id", CONTAINER];
const ROLE = "arn:aws:iam::484888470752:role/OrganizationAccountAccessRole";

// Secrets Manager stores a second value under one token only if it is the same value, so of two runs at once the later is refused.
const FIRST = "lights-accounts-stage-first-signing-keys";
/** The label of a value that is not the current one yet. */
const NEXT = "LIGHTS_ACCOUNTS_NEXT";

/** Where our own agents read the shown address, and where Terraform keeps the site's key (lights-accounts-stage.tf): both in this account. */
export const AGENTS = "workers-stage-agents/lights-accounts-review";
export const SITE = "workers-stage/lights/terraform";

const run = (command, args) => spawnSync(command, args, { encoding: "utf8" });

/** The AWS CLI as the administering role in the Dolphin account, or why not. */
export function inDolphin(sh = run, secrets = secretsManager) {
  const got = sh("aws", ["sts", "assume-role", "--role-arn", ROLE, "--role-session-name", "lights-accounts-stage-key", "--region", "us-west-1", "--output", "json"]);
  if (got.status !== 0) throw new Error(`no session in the Dolphin account: ${got.stderr.trim()}`);
  let session;
  try {
    session = JSON.parse(got.stdout).Credentials;
  } catch {
    session = null; // said without the answer, which may hold a credential
  }
  if (
    typeof session?.AccessKeyId !== "string" || !session.AccessKeyId ||
    typeof session.SecretAccessKey !== "string" || !session.SecretAccessKey ||
    typeof session.SessionToken !== "string" || !session.SessionToken
  ) throw new Error("no session in the Dolphin account: the answer could not be read");
  const env = {
    AWS_ACCESS_KEY_ID: session.AccessKeyId,
    AWS_SECRET_ACCESS_KEY: session.SecretAccessKey,
    AWS_SESSION_TOKEN: session.SessionToken,
    AWS_PROFILE: undefined, // either would make the CLI ignore the session
    AWS_DEFAULT_PROFILE: undefined,
  };
  return (args, input) => secrets(args, input, env);
}

const drawn = (n, from) => Array.from({ length: n }, () => from[randomInt(from.length)]).join("");
const unguessable = () => drawn(32, "abcdefghijklmnopqrstuvwxyz0123456789");
const person = (who) =>
  `lights-stage-${who}-${unguessable()}@family-smoke.invalid ${drawn(16, "23456789ABCDEFGHJKMNPQRSTVWXYZ")}`;

const today = () => new Date().toISOString().slice(0, 10);
/** One new P-256 key under that name, as the service takes a list of them. */
async function signingKey(kid) {
  const pair = await webcrypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, true, ["sign", "verify"]);
  const { kty, crv, x, y, d } = await webcrypto.subtle.exportKey("jwk", pair.privateKey);
  return JSON.stringify([{ kid, jwk: { kty, crv, x, y, d } }]);
}

/** The container's value, in the service's formats (dolphin-labs services/identity/src/provider-keys.ts, token.ts and stage-codes.ts). */
export async function newValue() {
  const kid = `lights-stage-${today()}`;
  return JSON.stringify({
    AWS_FEDERATION_SIGNING_KEYS: await signingKey(kid),
    APP_TOKEN_KEY: `${kid}:${randomBytes(32).toString("hex")}`,
    CHECK_ACCOUNTS: `${person("one")}\n${person("other")}`,
  });
}

/** Stores new keys and people unless there are some, or unless AWS did not plainly say there are none. Returns what to say. */
export async function make(aws) {
  const held = aws(["describe-secret", ...AT, "--query", "length(keys(VersionIdsToStages || `{}`))", "--output", "text"]);
  if (held.status !== 0) throw new Error(`could not read ${CONTAINER}: ${held.stderr.trim()}`);
  if (held.stdout.trim() !== "0") return `${CONTAINER} already has a value; nothing was made`;
  const put = aws(["put-secret-value", ...AT, "--client-request-token", FIRST, "--secret-string", "file:///dev/stdin", "--query", "Name", "--output", "text"], await newValue());
  if (put.status !== 0) throw new Error(`could not store the keys: ${put.stderr.trim()}`);
  return `${CONTAINER}: two new signing keys and two made-up people are stored. Next: scripts/workers-stage-secrets.sh lights-accounts`;
}

/** What the container holds, and which version that is. Throws unless Lights' two keys are in it. */
function held(aws) {
  const got = aws(["get-secret-value", ...AT, "--query", "[VersionId, SecretString]", "--output", "json"]);
  if (got.status !== 0) throw new Error(`could not read ${CONTAINER}: ${got.stderr.trim()}`);
  let read;
  let value;
  try {
    let text;
    [read, text] = JSON.parse(got.stdout);
    value = JSON.parse(text);
  } catch {
    value = null; // the parser's own message would quote the value
  }
  if (typeof read !== "string" || !read || typeof value?.AWS_FEDERATION_SIGNING_KEYS !== "string" || typeof value.APP_TOKEN_KEY !== "string")
    throw new Error(`${CONTAINER} does not hold Lights' two keys; make them first`);
  return { read, value };
}

/**
 * Stores `more` beside what was read, which stays as it is. The new value becomes the current one only if the current one is still the one
 * that was read, which Secrets Manager checks and does in one step: of two runs at once the later is refused, and neither puts back what the
 * other replaced.
 */
function beside(aws, { read, value }, more, what) {
  const put = aws(
    ["put-secret-value", ...AT, "--version-stages", NEXT, "--secret-string", "file:///dev/stdin", "--query", "VersionId", "--output", "text"],
    JSON.stringify({ ...value, ...more }),
  );
  if (put.status !== 0) throw new Error(`could not store ${what}: ${put.stderr.trim()}`);
  const moved = put.stdout.trim();
  if (!moved) throw new Error(`could not store ${what}: Secrets Manager returned no version id`);
  const current = aws(["update-secret-version-stage", ...AT, "--version-stage", "AWSCURRENT", "--move-to-version-id", moved, "--remove-from-version-id", read]);
  if (current.status !== 0) throw new Error(`what was stored is not in use, since the container could not be changed, or was changed by somebody else meanwhile. Run this again: ${current.stderr.trim()}`);
}

/** Stores the whole list of the test people's addresses beside the keys. Returns what to say, never an address. */
export function testers(given, aws) {
  const all = given.trim().split(/\s+/);
  if (all.length > 12 || new Set(all).size !== all.length || !all.every((a) => /^[a-z0-9._-]{1,64}@privaterelay\.appleid\.com$/.test(a)))
    throw new Error("what came on stdin is not one to twelve different relay addresses of Apple's; nothing was stored");
  beside(aws, held(aws), { TEST_ADDRESSES: all.join(" ") }, "the addresses");
  return `${CONTAINER}: the test people's addresses are stored, ${all.length} in all. Next: scripts/workers-stage-secrets.sh lights-accounts`;
}

/**
 * Draws one address at Amazon's mailbox simulator, which is no person's, and stores it beside the keys: the service shows its code to whoever
 * asks, and mails none (dolphin-labs services/identity/src/stage-codes.ts). So nobody types or picks it. Then our agents get it, through
 * `here`, the caller's own account. One that is there stays, and is only given to them again. Returns what to say, never the address.
 */
export function review(aws, here) {
  const was = held(aws);
  const there = was.value.REVIEW_ADDRESS;
  if (there !== undefined && !/^success\+[a-z0-9]{32}@simulator\.amazonses\.com$/.test(there))
    throw new Error(`${CONTAINER} has a REVIEW_ADDRESS that wasn't made here; nothing was stored`);
  const address = there ?? `success+${unguessable()}@simulator.amazonses.com`;
  if (there === undefined) beside(aws, was, { REVIEW_ADDRESS: address }, "the address");
  const told = here(["put-secret-value", "--region", "us-west-1", "--secret-id", AGENTS, "--secret-string", "file:///dev/stdin", "--query", "Name", "--output", "text"], JSON.stringify({ address }));
  if (told.status !== 0) throw new Error(`${CONTAINER} has the shown address, but ${AGENTS} may not. Run this again: ${told.stderr.trim()}`);
  return `${CONTAINER}: the shown address ${there === undefined ? "is stored" : "was there already"}, and ${AGENTS} has it. Next: scripts/workers-stage-secrets.sh lights-accounts`;
}

/**
 * Adds what the service's sign-in page needs (dolphin-labs services/identity/src/provider.ts): the key that signs its tokens, and the secret that
 * its refresh tokens and nonces are made with. Those that are there stay. Returns what to say.
 */
export async function signIn(aws) {
  const was = held(aws);
  const there = ["OIDC_SIGNING_KEYS", "OIDC_SECRET"].filter((name) => Object.hasOwn(was.value, name));
  if (there.length === 2) return `${CONTAINER} already holds the sign-in page's two secrets; nothing was made`;
  if (there.length) throw new Error(`${CONTAINER} holds ${there[0]} and not the other of the sign-in page's two secrets; nothing was made`);
  const more = { OIDC_SIGNING_KEYS: await signingKey(`lights-stage-sign-in-${today()}`), OIDC_SECRET: randomBytes(32).toString("hex") };
  beside(aws, was, more, "the sign-in page's secrets");
  return `${CONTAINER}: the sign-in page's two secrets are stored beside the rest. Next: scripts/workers-stage-secrets.sh lights-accounts`;
}

/** The public half of the staging site's own key, as the service's setting APP_SERVER_KEYS takes it. No message has the key. */
export function sitePublic(here) {
  const got = here(["get-secret-value", "--region", "us-west-1", "--secret-id", SITE, "--query", "SecretString", "--output", "text"]);
  if (got.status !== 0) throw new Error(`could not read ${SITE}: ${got.stderr.trim()}`);
  let key;
  try {
    key = JSON.parse(got.stdout).DOLPHIN_ACCOUNTS_KEY;
  } catch {
    key = undefined; // the parser's own message would quote the value
  }
  if (typeof key !== "string" || !/^lights-stage-site-\d{4}-\d{2}-\d{2}:[0-9a-f]{64}$/.test(key))
    throw new Error(`${SITE} does not hold the site's own key: apply first (lights-accounts-stage.tf)`);
  return publicHalf(key);
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const [what, ...more] = process.argv.slice(2);
    const does = {
      testers: () => testers(readFileSync(0, "utf8"), inDolphin()),
      review: () => review(inDolphin(), secretsManager),
      "sign-in": () => signIn(inDolphin()),
      "site-public": () => sitePublic(secretsManager),
    };
    if (more.length || (what !== undefined && !Object.hasOwn(does, what))) throw new Error("usage: lights-accounts-stage-key.mjs [testers | review | sign-in | site-public]");
    console.log(what === undefined ? await make(inDolphin()) : await does[what]());
  } catch (error) {
    console.error(error.message);
    process.exit(1);
  }
}
