// The secrets of Family's rehearsal directory, and its end (family-identity-rehearsal.tf; README.md, "Family's rehearsal directory"):
//   node scripts/family-identity-rehearsal.mjs make      draws all of them once, and stores them
//   node scripts/family-identity-rehearsal.mjs load      gives the Worker its own
//   node scripts/family-identity-rehearsal.mjs next 1    gives it the first of the copies' signing keys that lie ready (2, 3: the later ones),
//                                                        beside the deploy that closes the directory for a restore
//   node scripts/family-identity-rehearsal.mjs delete    deletes the Worker with all that it stores. There is no way back.
// Run it on the primary jumpbox, in the applied checkout. No secret is on a command line, in a file or printed; public halves are.
//
// THE NAME STANDS HERE AND NOWHERE ELSE, and no argument changes it: the token that loads and deletes this Worker could do the same to staging's,
// with every key in it. Before each change the live Worker is read, and it has to say itself that it is the rehearsal's.
import { spawnSync } from "node:child_process";
import { createPrivateKey, createPublicKey, randomBytes, randomInt, webcrypto } from "node:crypto";
import { pathToFileURL } from "node:url";

export const WORKER = "family-identity-rehearsal";
const ISSUER = "https://family-identity-rehearsal.dolphin-labs.dev/aws-federation";
const ACCOUNT = "12ea67fb7ced068de03f35c22688e436";
const OWN = "family-rehearsal/identity";
const FILL = "family-rehearsal/fill";
/** Each restore needs a signing key that was never used. Four or five are planned with their repeats, and `make` draws only once. */
export const RESTORES = 8;

// The CLI opens /dev/stdin by name, which Linux allows on a pipe and not on the socket Node gives a child: `cat` makes the pipe.
const cli = (args, { input = "", env = {} } = {}) =>
  spawnSync("sh", ["-c", 'cat | aws "$@"', "aws", ...args, "--output", "text"], { input, encoding: "utf8", env: { ...process.env, ...env } });

const drawn = (n, from) => Array.from({ length: n }, () => from[randomInt(from.length)]).join("");
const seedKey = (kid) => `${kid}:${randomBytes(32).toString("hex")}`;

/** The public half of a seed key, `kid:` and 32 bytes in hex. */
export function publicHalf(key) {
  const [kid, seed] = key.split(":");
  const der = Buffer.from(`302e020100300506032b657004220420${seed}`, "hex");
  const { x } = createPublicKey(createPrivateKey({ key: der, format: "der", type: "pkcs8" })).export({ format: "jwk" });
  return `${kid}:${Buffer.from(x, "base64url").toString("hex")}`;
}

/** All of them, drawn anew: the Worker's own, the copies' keys for the restores, and what the filling program needs. */
export async function draw() {
  const pair = await webcrypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, true, ["sign", "verify"]);
  const { kty, crv, x, y, d } = await webcrypto.subtle.exportKey("jwk", pair.privateKey);
  const small = "abcdefghijklmnopqrstuvwxyz0123456789";
  // as the service takes them (dolphin-labs services/identity/src/stage-codes.ts): where no mail can come, with a code of 16
  const fixed = ["parent", "other"].map((who) => ({
    address: `${who}-${drawn(32, small)}@family-smoke.invalid`,
    code: drawn(16, "23456789ABCDEFGHJKMNPQRSTVWXYZ"),
  }));
  const one = `check+${drawn(32, small)}@family-test.dolphin-labs.dev`;
  const shown = [one, one.replace("@", "-second@")];
  return {
    own: {
      worker: {
        AWS_FEDERATION_SIGNING_KEYS: JSON.stringify([{ kid: "family-rehearsal-aws", jwk: { kty, crv, x, y, d } }]),
        APP_TOKEN_KEY: seedKey("family-rehearsal-app"),
        COPIES_SIGNING_KEY: seedKey("family-rehearsal-copies-0"),
        CHECK_ACCOUNTS: fixed.map(({ address, code }) => `${address} ${code}`).join("\n"),
        REVIEW_ADDRESS: shown.join(" "),
      },
      next: Array.from({ length: RESTORES }, (_, i) => seedKey(`family-rehearsal-copies-${i + 1}`)),
    },
    fill: {
      REHEARSAL_ACCOUNTS: JSON.stringify({ fixed, shown }),
      REHEARSAL_FAMILY_KEY: seedKey("family-rehearsal"),
      // a test key for the rehearsal: the Worker never gets it, and nothing but the rehearsal takes its public half
      REHEARSAL_TEST_KEY: seedKey("family-rehearsal-test"),
    },
  };
}

const inOwn = (name) => ["--region", "us-west-1", "--secret-id", name];
const said = (r) => r.stderr.trim() || `exit ${r.status}`;

/** The environment of an hour in Family's staging account, or a throw: this account's own credentials would write in the wrong one. */
function inFamilys(aws, account) {
  const r = aws(["sts", "assume-role", "--role-arn", `arn:aws:iam::${account}:role/OrganizationAccountAccessRole`, "--role-session-name", "family-identity-rehearsal", "--query", "Credentials.[AccessKeyId,SecretAccessKey,SessionToken]"]);
  const [id, secret, token] = r.status === 0 ? r.stdout.trim().split(/\s+/) : [];
  if (!token || token === "None") throw new Error(`no session in the Family account: ${said(r)}`);
  return { AWS_ACCESS_KEY_ID: id, AWS_SECRET_ACCESS_KEY: secret, AWS_SESSION_TOKEN: token, AWS_PROFILE: "", AWS_DEFAULT_PROFILE: "" };
}
const familysAccount = () => {
  const r = spawnSync("sh", ["-c", "terraform output -json family_terraform | jq -r .account_id"], { encoding: "utf8" });
  const id = r.stdout.trim();
  if (!/^\d{12}$/.test(id)) throw new Error("no Family account in Terraform's outputs: run this in the applied checkout");
  return id;
};

/** Stores all of them, each container only while it is empty. The filling program's goes first: without it the other is of no use. */
export async function make({ aws = cli, account = familysAccount() } = {}) {
  const there = inFamilys(aws, account);
  for (const [name, env] of [[FILL, there], [OWN, {}]]) {
    const held = aws(["secretsmanager", "describe-secret", ...inOwn(name), "--query", "length(keys(VersionIdsToStages || `{}`))"], { env });
    if (held.status !== 0) throw new Error(`could not read ${name}: ${said(held)}; nothing was made`);
    if (held.stdout.trim() !== "0") throw new Error(`${name} already has a value; nothing was made. Both are made together: if only one has one, delete that value first`);
  }
  const { own, fill } = await draw();
  for (const [name, env, value] of [[FILL, there, fill], [OWN, {}, own]]) {
    const put = aws(["secretsmanager", "put-secret-value", ...inOwn(name), "--secret-string", "file:///dev/stdin", "--query", "Name"], { input: JSON.stringify(value), env });
    if (put.status !== 0) throw new Error(`could not store ${name}: ${said(put)}`);
  }
  return [
    `${OWN} and ${FILL} are stored. Next: \`load\``,
    "The public halves, for dolphin-labs (no secrets):",
    `  FAMILY_NOTE_KEYS         ${publicHalf(fill.REHEARSAL_FAMILY_KEY)}`,
    `  the test key             ${publicHalf(fill.REHEARSAL_TEST_KEY)}`,
    `  the copies' key, now     ${publicHalf(own.worker.COPIES_SIGNING_KEY)}`,
    ...own.next.map((key, i) => `  for restore ${i + 1}            ${publicHalf(key)}`),
  ].join("\n");
}

function held(aws) {
  const got = aws(["secretsmanager", "get-secret-value", ...inOwn(OWN), "--query", "SecretString"]);
  if (got.status !== 0) throw new Error(`could not read ${OWN}: ${said(got)}`);
  let value;
  try {
    value = JSON.parse(got.stdout);
  } catch {} // said below, without what was read
  const names = ["APP_TOKEN_KEY", "AWS_FEDERATION_SIGNING_KEYS", "CHECK_ACCOUNTS", "COPIES_SIGNING_KEY", "REVIEW_ADDRESS"];
  if (Object.keys(value?.worker ?? {}).sort().join() !== names.join() || value.next?.length !== RESTORES || !JSON.stringify(value.worker.AWS_FEDERATION_SIGNING_KEYS).includes("family-rehearsal"))
    throw new Error(`${OWN} does not hold what \`make\` stores`);
  return value;
}

/** Cloudflare, for this one Worker. */
function cloudflare({ aws, send }) {
  const got = aws(["secretsmanager", "get-secret-value", ...inOwn("cloudflare-workers-deploy-token"), "--query", "SecretString"]);
  if (got.status !== 0) throw new Error(`could not read Cloudflare's token: ${said(got)}`);
  const headers = { authorization: `Bearer ${got.stdout.trim()}`, "content-type": "application/json" };
  const base = `https://api.cloudflare.com/client/v4/accounts/${ACCOUNT}/workers`;
  return async (method, path, body) => {
    const r = await send(`${base}${path}`, { method, headers, redirect: "error", ...(body && { body: JSON.stringify(body) }) });
    const answer = await r.json().catch(() => null);
    return { status: r.status, ok: r.ok && answer?.success === true, result: answer?.result, total: answer?.result_info?.total_count, errors: (answer?.errors ?? []).map((e) => e.code) };
  };
}

/**
 * Why the live Worker isn't the rehearsal's, or null. By what it says itself: its issuer, and each setting that names a thing of its own. One that is
 * still shut names only the first two.
 */
export function notOurs(bindings) {
  const text = Object.fromEntries(bindings.filter((b) => b.type === "plain_text").map((b) => [b.name, b.text]));
  if (text.AWS_FEDERATION_ISSUER !== ISSUER) return "its issuer is another one";
  const named = ["AWS_FEDERATION_SUBJECT", "AWS_LOCKS_TABLE", "AWS_COPIES_BUCKET", "AWS_KMS_ROLE_ARN", "AWS_LOCKS_ROLE_ARN", "AWS_COPIES_ROLE_ARN", "FAMILY_NOTE_KEYS"];
  const wrong = named.filter((name) => (name === "AWS_FEDERATION_SUBJECT" || text[name] !== undefined) && !text[name]?.includes("rehearsal"));
  return wrong.length ? `${wrong.join(", ")} does not say "rehearsal"` : null;
}

async function ours(cf) {
  const r = await cf("GET", `/scripts/${WORKER}/settings`);
  if (r.status === 404 && r.errors.includes(10007)) return false;
  if (!r.ok || !Array.isArray(r.result?.bindings)) throw new Error(`could not read the live Worker (HTTP ${r.status}); nothing was changed`);
  const why = notOurs(r.result.bindings);
  if (why) throw new Error(`the live ${WORKER} is not the rehearsal's: ${why}; nothing was changed`);
  return true;
}

async function put(cf, secrets) {
  if (!(await ours(cf))) throw new Error(`there is no Worker ${WORKER} yet; nothing was loaded`);
  for (const [name, text] of Object.entries(secrets)) {
    const r = await cf("PUT", `/scripts/${WORKER}/secrets`, { name, text, type: "secret_text" });
    if (!r.ok) throw new Error(`${name} was not loaded (HTTP ${r.status}). Run this again`);
  }
  return Object.keys(secrets).join(", ");
}

export async function load({ aws = cli, send = fetch } = {}) {
  return `loaded into ${WORKER}: ${await put(cloudflare({ aws, send }), held(aws).worker)}`;
}

/**
 * Gives it one of the keys that lie ready. The container is told first which one is in use, so that a later `load` gives this one
 * and never one that has signed before. If the Worker then can't be reached, the same call again does the rest.
 */
export async function next(which, { aws = cli, send = fetch } = {}) {
  if (!/^[1-9]$/.test(which) || Number(which) > RESTORES) throw new Error(`which of the ${RESTORES} keys that lie ready: 1 to ${RESTORES}`);
  const value = held(aws);
  const key = value.next[Number(which) - 1];
  const now = value.next.indexOf(value.worker.COPIES_SIGNING_KEY) + 1; // 0: the one it began with
  if (Number(which) < now) throw new Error(`key ${now} is in use, and key ${which} has signed before: it is never used again`);
  const cf = cloudflare({ aws, send });
  if (!(await ours(cf))) throw new Error(`there is no Worker ${WORKER} yet; nothing was changed`);
  if (Number(which) > now) {
    value.worker.COPIES_SIGNING_KEY = key;
    const kept = aws(["secretsmanager", "put-secret-value", ...inOwn(OWN), "--secret-string", "file:///dev/stdin", "--query", "Name"], { input: JSON.stringify(value) });
    if (kept.status !== 0) throw new Error(`could not note which key is in use: ${said(kept)}; nothing was changed`);
  }
  await put(cf, { COPIES_SIGNING_KEY: key });
  return `${WORKER} signs its copies with ${publicHalf(key)} from now on. The restore's image has to name this one as its next`;
}

/** Deletes it with both of its objects, and looks afterwards. `sure`: the name, typed by a person. */
export async function remove(sure, { aws = cli, send = fetch } = {}) {
  if (sure !== WORKER) throw new Error(`type the Worker's name after \`delete\`: ${WORKER}. It goes with every key and household that it stores, for good`);
  const cf = cloudflare({ aws, send });
  if (!(await ours(cf))) return `there is no Worker ${WORKER} any more`;
  const r = await cf("DELETE", `/scripts/${WORKER}?force=true`);
  if (!r.ok) throw new Error(`it was not deleted (HTTP ${r.status})`);
  if (await ours(cf)) throw new Error("Cloudflare said that it is deleted, and it is still there");
  const stores = await cf("GET", "/durable_objects/namespaces?per_page=1000");
  if (!stores.ok || !Array.isArray(stores.result)) throw new Error("the Worker is gone. Whether its stores are, Cloudflare didn't say: look again");
  if (stores.result.some((s) => s.script === WORKER)) throw new Error("the Worker is gone, and a store of its is still there");
  if (!(stores.total <= stores.result.length)) throw new Error("the Worker is gone. Whether its stores are isn't known: Cloudflare has more than it listed");
  return `${WORKER} is gone, with its stores. Next: switch off family-identity-rehearsal.tf`;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const [, , what, which, more] = process.argv;
    const does = { make: () => make(), load: () => load(), next: () => next(which ?? ""), delete: () => remove(which) }[what];
    if (!does || more !== undefined || (which !== undefined && !["next", "delete"].includes(what)))
      throw new Error("usage: family-identity-rehearsal.mjs make | load | next <1-3> | delete <the Worker's name>");
    console.log(await does());
  } catch (error) {
    console.error(error.message);
    process.exit(1);
  }
}
