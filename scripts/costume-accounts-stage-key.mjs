// Makes the two signing keys of Costume Party's accounts on staging and stores them in Secrets Manager, once:
//   node scripts/costume-accounts-stage-key.mjs
// and beside them, whenever there is a new one, the secret of Costume's Google web client on staging, which it reads from stdin:
//   read -rs S && printf %s "$S" | node scripts/costume-accounts-stage-key.mjs google; unset S
// Run it on the primary jumpbox, after the apply that makes the container (README, "Costume Party's accounts on staging").
// The first signs one thing, the service's tokens to AWS STS (costume-accounts-stage-keys.tf). The second signs its app tokens, which
// tell Costume's server who is asking. Both are Costume's own: nothing of Family's accepts them, and the loader refuses Family's here.
// They go from this process to the AWS CLI's stdin and are never on a command line, in a file or printed. A container with a value is
// left alone, except that `google` puts Google's secret beside its two keys, or in place of the one before.
import { randomBytes, webcrypto } from "node:crypto";
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { aws } from "./family-identity-stage-key.mjs";

export const CONTAINER = "workers-stage/costume-accounts";
const AT = ["--region", "us-west-1", "--secret-id", CONTAINER];

// Secrets Manager stores a second value under one token only if it is the same value, so of two runs at once the later is refused.
const FIRST = "costume-accounts-stage-first-signing-keys";

/** The container's value, in the service's formats (dolphin-labs services/identity/src/provider-keys.ts and src/token.ts). */
export async function newValue() {
  const pair = await webcrypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, true, ["sign", "verify"]);
  const { kty, crv, x, y, d } = await webcrypto.subtle.exportKey("jwk", pair.privateKey);
  const kid = `costume-stage-${new Date().toISOString().slice(0, 10)}`;
  return JSON.stringify({
    AWS_FEDERATION_SIGNING_KEYS: JSON.stringify([{ kid, jwk: { kty, crv, x, y, d } }]),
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

/** Stores the secret of Google's web client beside the two keys, which stay as they are. Returns what to say, never the secret. */
export function google(given, run = aws) {
  const secret = given.trim();
  if (!/^GOCSPX-[A-Za-z0-9_-]{20,64}$/.test(secret)) throw new Error("what came on stdin is not the secret of a Google web client (GOCSPX-...); nothing was stored");
  const held = run(["get-secret-value", ...AT, "--query", "SecretString", "--output", "text"]);
  if (held.status !== 0) throw new Error(`could not read ${CONTAINER}: ${held.stderr.trim()}`);
  let value;
  try {
    value = JSON.parse(held.stdout);
  } catch {
    value = null; // the parser's own message would quote the value
  }
  if (typeof value?.AWS_FEDERATION_SIGNING_KEYS !== "string" || typeof value.APP_TOKEN_KEY !== "string") throw new Error(`${CONTAINER} does not hold Costume's two keys; make them first`);
  const put = run(["put-secret-value", ...AT, "--secret-string", "file:///dev/stdin", "--query", "Name", "--output", "text"], JSON.stringify({ ...value, GOOGLE_CLIENT_SECRET: secret }));
  if (put.status !== 0) throw new Error(`could not store the secret: ${put.stderr.trim()}`);
  return `${CONTAINER}: Google's secret is stored beside the two keys. Next: scripts/workers-stage-secrets.sh costume-accounts`;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const [what, ...more] = process.argv.slice(2);
    if (more.length || (what !== undefined && what !== "google")) throw new Error("usage: costume-accounts-stage-key.mjs [google]");
    console.log(what ? google(readFileSync(0, "utf8")) : await make());
  } catch (error) {
    console.error(error.message);
    process.exit(1);
  }
}
