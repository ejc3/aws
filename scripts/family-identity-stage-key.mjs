// Makes the signing keys of Family's staging identity service and stores them in Secrets Manager, each once:
//   node scripts/family-identity-stage-key.mjs              the key of its AWS federation issuer
//   node scripts/family-identity-stage-key.mjs app-token    beside it, the key it signs people's app tokens with
//   node scripts/family-identity-stage-key.mjs copies       beside it, the key it signs the copies of Family's keys with
//   node scripts/family-identity-stage-key.mjs checks       beside it, the two accounts that a release's checks sign in as
//   node scripts/family-identity-stage-key.mjs review       beside it, two addresses whose code is shown, for a made-up household of two
//   node scripts/family-identity-stage-key.mjs visitors     beside it, the key by which Family's website states who its visitor is
//   node scripts/family-identity-stage-key.mjs tests        beside it, ten addresses whose code is really mailed, to Family's test inbox
//   node scripts/family-identity-stage-key.mjs load         gives the Worker what the container holds, and says if a deploy may have lost it; then our agents the shown addresses and the tests'
// `checks`, `review` and `tests` take `anew` after them: new codes for the same two accounts, or new addresses.
// Run it on the primary jumpbox, after the apply that makes the container (family-identity-stage.tf has the
// order). The first key signs one thing, the broker's tokens to AWS STS (family-key-broker.tf). The second signs what tells
// Family's API who is asking, once dolphin-labs opens routes there. The third shows whoever restores that a copy is the
// service's own (dolphin-labs docs/family/KEY-COPIES.md): its public half is printed, to be kept with what restores.
// Each key goes from this process to the AWS CLI's stdin and is never on a command line, in a file or printed. A key that is
// there is left alone: replacing one is a rotation, in which both keys must be accepted for a time. The checks' codes and the
// shown addresses are no keys (dolphin-labs docs/IDENTITY-SERVICE.md, "Codes on staging"): there the old one just stops.
import { spawnSync } from "node:child_process";
import { createPrivateKey, createPublicKey, randomBytes, randomInt, webcrypto } from "node:crypto";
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

const drawn = (n, from) => Array.from({ length: n }, () => from[randomInt(from.length)]).join("");

/**
 * The two accounts of the release's checks, a line each, as the service takes them (dolphin-labs services/identity/src/stage-codes.ts):
 * an address where no mail can come, and a code of 16. `old`: what is there, whose addresses are kept, since the accounts are theirs.
 */
export function checkAccounts(old) {
  const code = () => drawn(16, "23456789ABCDEFGHJKMNPQRSTVWXYZ");
  if (old === undefined) return ["parent", "other"].map((who) => `${who}-${drawn(32, "abcdefghijklmnopqrstuvwxyz0123456789")}@family-smoke.invalid ${code()}`).join("\n");
  const lines = old.split("\n").map((line) => /^((?:parent|other)-[a-z0-9]{32}@family-smoke\.invalid) \S+$/.exec(line)?.[1]);
  if (lines.length !== 2 || !lines.every(Boolean)) throw new Error("the checks' accounts that are there are not two of ours; nothing was made");
  return lines.map((address) => `${address} ${code()}`).join("\n");
}

/** Where our own agents read the shown addresses (family-identity-stage.tf): whoever may already open the service through Access. */
export const AGENTS = "workers-stage-agents/family-identity-review";

const MADE_UP = /^(check\+[a-z0-9]{32}@family-test\.dolphin-labs\.dev) (check\+[a-z0-9]{32}-second@family-test\.dolphin-labs\.dev)$/;
const ours = (v) => {
  const [, one, two] = MADE_UP.exec(v) ?? [];
  return one !== undefined && two === one.replace("@", "-second@") ? { first: one, second: two } : null;
};

/**
 * Two addresses whose code the service shows to whoever asks (dolphin-labs services/identity/src/stage-codes.ts). So they are drawn here,
 * and nobody types or picks them. What the service mails them goes to Family's test inbox (family-stage-test-inbox.tf), and never to a person.
 */
export function shownAddresses() {
  const one = `check+${drawn(32, "abcdefghijklmnopqrstuvwxyz0123456789")}@family-test.dolphin-labs.dev`;
  return `${one} ${one.replace("@", "-second@")}`;
}

/** Where they read the tests' addresses. */
export const TESTS = "workers-stage-agents/family-identity-tests";
const TEN = 10;
const tenOurs = (v) => {
  const all = typeof v === "string" ? v.split(" ") : [];
  const good = all.length === TEN && new Set(all).size === TEN && all.every((a) => /^check\+[a-z0-9]{32}@family-test\.dolphin-labs\.dev$/.test(a));
  return good ? { addresses: all } : null;
};
/** Ten addresses of a rehearsal, each drawn by itself: whoever knows one knows none of the others. Their codes are mailed and never shown. */
export const testAddresses = () =>
  Array.from({ length: TEN }, () => `check+${drawn(32, "abcdefghijklmnopqrstuvwxyz0123456789")}@family-test.dolphin-labs.dev`).join(" ");

/** What our agents are told once the Worker has it: the name in the container, the secret, and the value they get. */
const TOLD = [
  { name: "REVIEW_ADDRESS", to: AGENTS, value: ours },
  { name: "TEST_ADDRESSES", to: TESTS, value: tenOurs },
];

/** The label of a value that is not the current one yet. */
const NEXT = "FAMILY_IDENTITY_NEXT";

/** What is added beside the federation key, by the word that asks for it. `anew`: what makes it, also a second time. */
export const ADDED = {
  // held by two: this service checks with it, and Family's website signs with it, whose loader takes it from here
  visitors: { name: "VISITOR_KEYS", what: "the key that the website states its visitors with", first: () => randomBytes(32).toString("hex") },
  "app-token": { name: "APP_TOKEN_KEY", what: "an app-token key" },
  copies: { name: "COPIES_SIGNING_KEY", what: "a key that signs the copies", shown: true },
  checks: { name: "CHECK_ACCOUNTS", what: "the checks' accounts", anew: (_run, old) => checkAccounts(old) },
  // `right`: whether what is held was made here
  review: { name: "REVIEW_ADDRESS", what: "the two shown addresses", anew: () => shownAddresses(), right: ours },
  tests: { name: "TEST_ADDRESSES", what: "the tests' ten addresses", anew: () => testAddresses(), right: tenOurs },
};

const REPO = "repos/dolphin-labs-hq/dolphin-labs";
const DEPLOY = "deploy-family-identity";
const gh = (args) => spawnSync("gh", ["api", ...args], { encoding: "utf8" });

/** Whether the service's deploy check knows the name: as a key every open route needs, or as one that staging may hold. */
const knows = (check, name) =>
  check.split("\n").some((line) => line === `const ${name} = "${name}";` || (/^\s*mayHold: \[/.test(line) && line.includes(`"${name}"`)));

/**
 * Why it can't be ruled out that a deploy is running, or null. First the newest runs in one question: between two of its jobs a run may
 * go back from running to waiting, and one question sees it wherever it is. Then by state, since a run that is started again keeps its
 * old place in the list, which may be further down.
 */
function deploying(ask) {
  const newest = ["per_page=100", '[.workflow_runs[] | select(.status != "completed")] | length'];
  const states = ["requested", "waiting", "pending", "queued", "in_progress"].map((state) => [`status=${state}&per_page=1`, ".total_count"]);
  for (const [which, count] of [newest, ...states]) {
    const runs = ask([`${REPO}/actions/workflows/${DEPLOY}.yml/runs?${which}`, "--jq", count]);
    if (runs.status !== 0) return `could not see whether a deploy is running: ${runs.stderr.trim()}`;
    if (runs.stdout.trim() !== "0") return `a ${DEPLOY} run is going on: wait for its end`;
  }
  return null;
}

/**
 * Why the Worker may not hold this key yet, or null. The deploy's check refuses a Worker with a secret it doesn't know,
 * and a secret loaded while a deploy uploads can be lost. The tag is on the commit that was last deployed.
 */
export function tooEarly(name, ask = gh) {
  const check = ask([`${REPO}/contents/services/identity/scripts/deploy-check.mjs?ref=release/${DEPLOY}`, "-H", "Accept: application/vnd.github.raw"]);
  if (check.status !== 0) return `could not read the deployed service's check: ${check.stderr.trim()}`;
  if (!knows(check.stdout, name)) return `the service that is deployed does not know ${name} yet, and would refuse every later deploy`;
  return deploying(ask);
}

const LOADER = "scripts/workers-stage-secrets.sh";
const loader = () => spawnSync(LOADER, ["family-identity"], { cwd: new URL("..", import.meta.url), stdio: "inherit" });

/** What the container holds now, and which version that is. */
function held(run) {
  const got = run(["get-secret-value", ...AT, "--query", "[VersionId, SecretString]", "--output", "json"]);
  if (got.status !== 0) return { why: got.stderr.trim() };
  try {
    const [version, value] = JSON.parse(got.stdout);
    return { version, holds: JSON.parse(value) };
  } catch {
    return { why: `${CONTAINER} could not be read as JSON` }; // without what was read
  }
}

/** Gives our agents the addresses that they use, each only if there are any. Which secret may be without them, and why, or null. */
function tell(run, holds) {
  for (const { name, to, value } of TOLD) {
    if (holds[name] === undefined) continue;
    if (!value(holds[name])) return `${to} may not have the addresses. Run this again: ${name} wasn't made here`;
    const put = run(["put-secret-value", "--region", "us-west-1", "--secret-id", to, "--secret-string", "file:///dev/stdin", "--query", "Name", "--output", "text"], JSON.stringify(value(holds[name])));
    if (put.status !== 0) return `${to} may not have the addresses. Run this again: ${put.stderr.trim()}`;
  }
  return null;
}

/**
 * Loads the container into the Worker. A deploy that uploads meanwhile can lose the new values, and the Worker's list of names would not
 * show it, since an old value has the same name. So none may be running before, and none may have moved since. Our agents get the shown
 * addresses last, so never two that the Worker doesn't have yet: the container is the same before the load and after it.
 */
export function load(run = loader, ask = gh, now = Date.now, secrets = aws) {
  const why = deploying(ask);
  if (why) throw new Error(`${why}; nothing was loaded`);
  const before = held(secrets);
  if (before.why) throw new Error(`could not read ${CONTAINER}: ${before.why}; nothing was loaded`);
  // GitHub's clock and this one may differ
  const began = new Date(now() - 60_000).toISOString().replace(/\.\d+/, "");
  if (run().status !== 0) throw new Error("the load failed: the Worker has what it had, or some of the new values. Run this again");
  // every page: a run from long ago that was started again and has ended meanwhile keeps its old place in the list
  const moved = ask([`${REPO}/actions/workflows/${DEPLOY}.yml/runs?per_page=100`, "--paginate", "--jq", `.workflow_runs[] | select(.updated_at >= "${began}") | .id`]);
  if (moved.status !== 0 || moved.stdout.trim() !== "" || deploying(ask))
    throw new Error(`a ${DEPLOY} run moved meanwhile, or GitHub didn't say whether one did, so the new values may be lost. Once it has ended, run this again`);
  const after = held(secrets);
  if (after.why || after.version !== before.version) throw new Error(`${CONTAINER} was changed meanwhile, or could not be read again, so the Worker may have either value. Run this again${after.why ? `: ${after.why}` : ""}`);
  const untold = tell(secrets, after.holds);
  if (untold) throw new Error(`the Worker has the new values, but ${untold}`);
  return "loaded, and no deploy came in between";
}

/**
 * Stores one of `ADDED` beside what the container holds, which it reads and puts back as it is. Unless that key is there. `anew`:
 * only if it is there, and in its place.
 * The new value first has a label of its own. It becomes the current one only if the current one is still the one that was read, which
 * Secrets Manager checks and does in one step: of two runs at once, for two keys or one, the later is refused and loses nobody's key.
 */
export async function add(which, run = aws, early = tooEarly, again = false) {
  const { name, what, shown, anew, right, first = newSeedKey } = ADDED[which];
  if (again && !anew) throw new Error(`${what} is not replaced here; nothing was made`);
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
  const there = Object.hasOwn(held, name);
  if (there && !again && right && !right(held[name])) throw new Error(`${CONTAINER} has a ${name} that wasn't made here: run \`${which} anew\`, then \`load\`; nothing was made`);
  if (there && !again) return `${CONTAINER} already has ${what}; nothing was made${half(held[name])}`;
  if (!there && again) throw new Error(`${CONTAINER} has no value to replace: run this without \`anew\`; nothing was made`);
  const key = anew ? anew(run, held[name]) : first();
  const put = run(
    ["put-secret-value", ...AT, "--version-stages", NEXT, "--secret-string", "file:///dev/stdin", "--query", "VersionId", "--output", "text"],
    JSON.stringify({ ...held, [name]: key }),
  );
  if (put.status !== 0) throw new Error(`could not store the key: ${put.stderr.trim()}`);
  const current = run(["update-secret-version-stage", ...AT, "--version-stage", "AWSCURRENT", "--move-to-version-id", put.stdout.trim(), "--remove-from-version-id", read]);
  if (current.status !== 0)
    throw new Error(`the key is not in use, since the container could not be changed, or was changed by somebody else meanwhile. Run this again: ${current.stderr.trim()}`);
  return `${CONTAINER}: ${what} ${again ? "is stored anew" : "is stored beside what was there"}. Next: node scripts/family-identity-stage-key.mjs load${half(key)}`;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const [, , which, anew, more] = process.argv;
    const fits = which === undefined || (which === "load" && anew === undefined) || (Object.hasOwn(ADDED, which) && (anew === undefined || (anew === "anew" && ADDED[which].anew)));
    if (!fits || more !== undefined) throw new Error("usage: family-identity-stage-key.mjs [app-token | copies | visitors | checks [anew] | review [anew] | tests [anew] | load]");
    console.log(await (which === undefined ? make() : which === "load" ? load() : add(which, aws, tooEarly, anew === "anew")));
  } catch (error) {
    console.error(error.message);
    process.exit(1);
  }
}
