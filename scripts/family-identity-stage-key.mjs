// Makes the signing key of Family's staging AWS federation issuer and stores it in Secrets Manager, once:
//   node scripts/family-identity-stage-key.mjs
// Run it on the primary jumpbox, after the apply that makes the container (family-identity-stage.tf has the
// order). The key signs one thing, the broker's tokens to AWS STS (family-key-broker.tf). It goes from this process to the
// AWS CLI's stdin and is never on a command line, in a file or printed. A container that already has a value is left alone:
// replacing the key is a rotation, in which both keys must be published for an hour.
import { spawnSync } from "node:child_process";
import { webcrypto } from "node:crypto";
import { pathToFileURL } from "node:url";

export const CONTAINER = "workers-stage/family-identity";
const AT = ["--region", "us-west-1", "--secret-id", CONTAINER];

// The CLI opens /dev/stdin by name, which Linux allows on a pipe and not on the socket Node gives a child: `cat` makes the
// pipe. The value is only ever on stdin; the arguments, which hold none of it, reach the shell as "$@".
const aws = (args, input) =>
  spawnSync("sh", ["-c", 'cat | aws secretsmanager "$@"', "aws", ...args], { input: input ?? "", encoding: "utf8" });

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

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    console.log(await make());
  } catch (error) {
    console.error(error.message);
    process.exit(1);
  }
}
