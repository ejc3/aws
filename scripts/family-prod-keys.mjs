// Makes the two keys that Family's production API signs with, each once, and stores them in production's account:
//   node scripts/family-prod-keys.mjs note    what it signs its notes to the key service with; shows the public half, for FAMILY_NOTE_KEYS
//   node scripts/family-prod-keys.mjs token   what it signs its own short-lived tokens with
// Run it on the primary jumpbox, after the first of the two applies of README's step 9, which makes the empty containers, and before the
// second. Staging's note key has a script of its own (family-note-key.mjs). Announce it (scripts/family-announce.sh).
// A key goes from this process to the AWS CLI's stdin, and the account's credentials to its environment. Neither is ever on a command line,
// in a file or on the screen. Terraform never has a key: its state would keep it.
// A key that is there is left alone and never read. Replacing the note key is described in family-note-key.mjs.
//
// If one is lost, nobody's data is: neither key opens anything. With a new token key, tokens that Family gave out itself end, and new ones
// are asked for. A new note key's public half has to be at the key service before the API uses it.
import { spawnSync } from "node:child_process";
import { randomBytes } from "node:crypto";
import { pathToFileURL } from "node:url";
import { aws as secretsManager, publicHalf } from "./family-identity-stage-key.mjs";

const REGION = "us-west-1";
const POINTER = "/infra/family-prod";

/** `seed:public`, both in hex, an Ed25519 pair. */
export function newPair() {
  const seed = randomBytes(32).toString("hex");
  return `${seed}:${publicHalf(`x:${seed}`).split(":")[1]}`;
}

export const KEYS = {
  note: {
    container: "constellation/prod/family-note",
    name: "FAMILY_NOTE_KEY",
    // of two runs at once, the later is refused: Secrets Manager takes a second value under one token only if it is the same
    first: "family-prod-note-key-first-value-only",
    value: () => `family-prod-note-${new Date().toISOString().slice(0, 10)}:${newPair()}`,
    says: (value) => {
      const [kid, , half] = value.split(":");
      return `Its public half, for FAMILY_NOTE_KEYS of production in dolphin-labs' services/identity: ${kid}:${half}`;
    },
  },
  token: {
    container: "constellation/prod/family-token",
    name: "FAMILY_TOKEN_KEY",
    first: "family-prod-token-key-first-value-only",
    value: newPair,
    says: () => "Nothing else has to know it.",
  },
};

const run = (command, args) => spawnSync(command, args, { encoding: "utf8" });

/** The AWS CLI as the administering role in production's account, or why not. */
export function inProduction(sh = run, secrets = secretsManager) {
  const out = sh("aws", ["ssm", "get-parameter", "--region", REGION, "--name", POINTER, "--query", "Parameter.Value", "--output", "text"]);
  let account;
  try {
    account = JSON.parse(out.stdout).account_id;
  } catch {
    account = undefined;
  }
  if (out.status !== 0 || !/^\d{12}$/.test(account ?? "")) throw new Error(`${POINTER} does not say which account is production's; nothing was made`);
  const role = `arn:aws:iam::${account}:role/FamilyAccountBootstrapRole`;
  const got = sh("aws", ["sts", "assume-role", "--role-arn", role, "--role-session-name", "family-prod-keys", "--region", REGION, "--output", "json"]);
  if (got.status !== 0) throw new Error(`no session in production's account: ${got.stderr.trim()}`);
  let session;
  try {
    session = JSON.parse(got.stdout).Credentials;
  } catch {
    session = null; // said without the answer, which may hold a credential
  }
  if (!session?.AccessKeyId || !session.SecretAccessKey || !session.SessionToken)
    throw new Error("no session in production's account: the answer could not be read");
  const env = {
    AWS_ACCESS_KEY_ID: session.AccessKeyId,
    AWS_SECRET_ACCESS_KEY: session.SecretAccessKey,
    AWS_SESSION_TOKEN: session.SessionToken,
    AWS_PROFILE: undefined, // either would make the CLI ignore the session
    AWS_DEFAULT_PROFILE: undefined,
    // With cli_history on in a config file, the CLI writes down what it sends, a value from stdin too. Nothing here needs either file.
    AWS_CONFIG_FILE: "/dev/null",
    AWS_SHARED_CREDENTIALS_FILE: "/dev/null",
  };
  return (args, input) => secrets(args, input, env);
}

/** Makes this key and stores it, unless something is there. */
export async function make(which, aws) {
  const { container, name, first, value: draw, says } = KEYS[which];
  const at = ["--region", REGION, "--secret-id", container];
  const held = aws(["describe-secret", ...at, "--query", "length(keys(VersionIdsToStages || `{}`))", "--output", "text"]);
  if (held.status !== 0 && /ResourceNotFoundException/.test(held.stderr))
    throw new Error(`${container} is not there: the first apply of dolphin-labs' production stack makes it; nothing was made`);
  if (held.status !== 0) throw new Error(`could not read ${container}, and nothing was made: ${held.stderr.trim()}`);
  if (held.stdout.trim() !== "0") return `${container} already has a value; nothing was made, and it was not read.`;
  const value = draw();
  const put = aws(
    ["put-secret-value", ...at, "--client-request-token", first, "--secret-string", "file:///dev/stdin", "--query", "Name", "--output", "text"],
    JSON.stringify({ [name]: value }),
  );
  if (/ResourceExistsException/.test(put.stderr)) throw new Error(`another run stored a key first, and this one was dropped: ${put.stderr.trim()}`);
  if (/AccessDenied|ValidationException|InvalidParameter|InvalidRequest|ResourceNotFound/.test(put.stderr))
    throw new Error(`the store refused the key, and nothing was stored: ${put.stderr.trim()}`);
  // the answer may be what got lost, and not the key: then this is the only time its public half can be told
  if (put.status !== 0)
    throw new Error(`could not store the key, or could not hear that it was stored: ${put.stderr.trim()}
Run this again. If it then says that there is a value, and nobody else ran it, the value is this key. ${says(value)}`);
  return `${container}: a new key is stored. ${says(value)}`;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const [which, ...more] = process.argv.slice(2);
    if (!Object.hasOwn(KEYS, which ?? "") || more.length) throw new Error("usage: family-prod-keys.mjs note|token");
    console.log(await make(which, inProduction()));
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
