// Makes the signing keys of Family's staging identity service and stores them in Secrets Manager, each once:
//   node scripts/family-identity-stage-key.mjs              the key of its AWS federation issuer
//   node scripts/family-identity-stage-key.mjs app-token    beside it, the key it signs people's app tokens with
//   node scripts/family-identity-stage-key.mjs copies       beside it, the key it signs the copies of Family's keys with
// Run it on the primary jumpbox, after the apply that makes the container (family-identity-stage.tf has the
// order). The first key signs one thing, the broker's tokens to AWS STS (family-key-broker.tf). The second signs what tells
// Family's API who is asking, once dolphin-labs opens routes there. The third shows whoever restores that a copy is the
// service's own (dolphin-labs docs/family/KEY-COPIES.md): its public half is printed, to be kept with what restores.
// Each key goes from this process to the AWS CLI's stdin and is never on a command line, in a file or printed. A key that is
// there is left alone: replacing one is a rotation, in which both keys must be accepted for a time.
import { spawnSync } from "node:child_process";
import { createPrivateKey, createPublicKey, randomBytes, webcrypto } from "node:crypto";
import { pathToFileURL } from "node:url";

export const CONTAINER = "workers-stage/family-identity";
const AT = ["--region", "us-west-1", "--secret-id", CONTAINER];

// The CLI opens /dev/stdin by name, which Linux allows on a pipe and not on the socket Node gives a child: `cat` makes the
// pipe. The value is only ever on stdin; the arguments, which hold none of it, reach the shell as "$@".
export const aws = (args, input, env) =>
  spawnSync("sh", ["-c", 'cat | aws secretsmanager "$@"', "aws", ...args], { input: input ?? "", encoding: "utf8", env: { ...process.env, ...env } });

// Secrets Manager stores a second value under one token only if it is the same value, so of two runs at once the later is
// refused rather than replacing a key the Worker may already hold.
const FIRST = "family-identity-stage-first-signing-key";

/** The container's value: the service's signing-key format (dolphin-labs services/identity/src/provider-keys.ts). */
export async function newValue() {
  const pair = await webcrypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, true, ["sign", "verify"]);
  const { kty, crv, x, y, d } = await webcrypto.subtle.exportKey("jwk", pair.privateKey);
  const kid = `family-stage-${new Date().toISOString().slice(0, 10)}`;
  return JSON.stringify({ AWS_FEDERATION_SIGNING_KEYS: JSON.stringify([{ kid, jwk: { kty, crv, x, y, d } }]) });
}

/** Stores a new key unless there is one, or unless AWS did not plainly say there is none. Returns what to say. */
export async function make(run = aws) {
  const held = run(["describe-secret", ...AT, "--query", "length(keys(VersionIdsToStages || `{}`))", "--output", "text"]);
  if (held.status !== 0) throw new Error(`could not read ${CONTAINER}: ${held.stderr.trim()}`);
  if (held.stdout.trim() !== "0") return `${CONTAINER} already has a value; nothing was made`;
  const put = run(["put-secret-value", ...AT, "--client-request-token", FIRST, "--secret-string", "file:///dev/stdin", "--query", "Name", "--output", "text"], await newValue());
  if (put.status !== 0) throw new Error(`could not store the key: ${put.stderr.trim()}`);
  return `${CONTAINER}: a new signing key is stored. Next: scripts/workers-stage-secrets.sh family-identity`;
}

/** A key as the service takes both (dolphin-labs services/identity/src/token.ts, outside.ts): `kid:` and an Ed25519 seed in hex. */
export const newSeedKey = () => `family-stage-${new Date().toISOString().slice(0, 10)}:${randomBytes(32).toString("hex")}`;

/** The public half of such a key, `kid:` and 32 bytes in hex. */
export function publicHalf(key) {
  const [kid, seed] = key.split(":");
  const der = Buffer.from(`302e020100300506032b657004220420${seed}`, "hex");
  const { x } = createPublicKey(createPrivateKey({ key: der, format: "der", type: "pkcs8" })).export({ format: "jwk" });
  return `${kid}:${Buffer.from(x, "base64url").toString("hex")}`;
}

/** The label of a value that is not the current one yet. */
const NEXT = "FAMILY_IDENTITY_NEXT";

/** The keys that are added beside the federation key, by the word that asks for each. */
export const ADDED = {
  "app-token": { name: "APP_TOKEN_KEY", what: "an app-token key" },
  copies: { name: "COPIES_SIGNING_KEY", what: "a key that signs the copies", shown: true },
};

const REPO = "repos/dolphin-labs-hq/dolphin-labs";
const DEPLOY = "deploy-family-identity";
const gh = (args) => spawnSync("gh", ["api", ...args], { encoding: "utf8" });

/**
 * Why the Worker may not hold this key yet, or null. The deploy's check refuses a Worker with a secret it doesn't know,
 * and a secret loaded while a deploy uploads can be lost. The tag is on the commit that was last deployed.
 */
export function tooEarly(name, ask = gh) {
  const check = ask([`${REPO}/contents/services/identity/scripts/deploy-check.mjs?ref=release/${DEPLOY}`, "-H", "Accept: application/vnd.github.raw"]);
  if (check.status !== 0) return `could not read the deployed service's check: ${check.stderr.trim()}`;
  if (!check.stdout.split("\n").includes(`const ${name} = "${name}";`)) return `the service that is deployed does not know ${name} yet, and would refuse every later deploy`;
  const runs = ask([`${REPO}/actions/workflows/${DEPLOY}.yml/runs?per_page=20`, "--jq", '[.workflow_runs[] | select(.status != "completed")] | length']);
  if (runs.status !== 0) return `could not see whether a deploy is running: ${runs.stderr.trim()}`;
  return runs.stdout.trim() === "0" ? null : `a ${DEPLOY} run is going on: wait for its end`;
}

/**
 * Stores one of `ADDED` beside what the container holds, which it reads and puts back as it is. Unless that key is there.
 * The new value first has a label of its own. It becomes the current one only if the current one is still the one that was read, which
 * Secrets Manager checks and does in one step: of two runs at once, for two keys or one, the later is refused and loses nobody's key.
 */
export async function add(which, run = aws, early = tooEarly) {
  const { name, what, shown } = ADDED[which];
  const why = early(name);
  if (why) throw new Error(`${why}; nothing was made`);
  const got = run(["get-secret-value", ...AT, "--query", "[VersionId, SecretString]", "--output", "json"]);
  if (got.status !== 0) throw new Error(`could not read ${CONTAINER}: ${got.stderr.trim()}`);
  let read;
  let held;
  try {
    let value;
    [read, value] = JSON.parse(got.stdout);
    held = JSON.parse(value);
  } catch {
    held = null; // said below, without the value
  }
  if (typeof held?.AWS_FEDERATION_SIGNING_KEYS !== "string") throw new Error(`${CONTAINER} does not hold the federation key; nothing was made`);
  const half = (key) => (shown ? `\nIts public half: ${publicHalf(key)}` : "");
  if (Object.hasOwn(held, name)) return `${CONTAINER} already has ${what}; nothing was made${half(held[name])}`;
  const key = newSeedKey();
  const put = run(
    ["put-secret-value", ...AT, "--version-stages", NEXT, "--secret-string", "file:///dev/stdin", "--query", "VersionId", "--output", "text"],
    JSON.stringify({ ...held, [name]: key }),
  );
  if (put.status !== 0) throw new Error(`could not store the key: ${put.stderr.trim()}`);
  const current = run(["update-secret-version-stage", ...AT, "--version-stage", "AWSCURRENT", "--move-to-version-id", put.stdout.trim(), "--remove-from-version-id", read]);
  if (current.status !== 0)
    throw new Error(`the key is not in use, since the container could not be changed, or was changed by somebody else meanwhile. Run this again: ${current.stderr.trim()}`);
  return `${CONTAINER}: ${what} is stored beside what was there. Next: scripts/workers-stage-secrets.sh family-identity${half(key)}`;
}

const WHICH = { undefined: () => make(), "app-token": () => add("app-token"), copies: () => add("copies") };
if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const [, , which, more] = process.argv;
    if (!Object.hasOwn(WHICH, String(which)) || more !== undefined) throw new Error("usage: family-identity-stage-key.mjs [app-token | copies]");
    console.log(await WHICH[which]());
  } catch (error) {
    console.error(error.message);
    process.exit(1);
  }
}
