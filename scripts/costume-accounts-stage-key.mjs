// Makes the two signing keys of Costume Party's accounts on staging and stores them in Secrets Manager, once:
//   node scripts/costume-accounts-stage-key.mjs
// Run it on the primary jumpbox, after the apply that makes the container (README, "Costume Party's accounts on staging").
// The first signs one thing, the service's tokens to AWS STS (costume-accounts-stage-keys.tf). The second signs its app tokens, which
// tell Costume's server who is asking. Both are Costume's own: nothing of Family's accepts them, and the loader refuses Family's here.
// They go from this process to the AWS CLI's stdin and are never on a command line, in a file or printed. A container with a value is
// left alone.
import { randomBytes, webcrypto } from "node:crypto";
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

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    if (process.argv.length > 2) throw new Error("usage: costume-accounts-stage-key.mjs");
    console.log(await make());
  } catch (error) {
    console.error(error.message);
    process.exit(1);
  }
}
