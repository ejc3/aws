// Makes the key that Family's staging API signs its notes to the identity service with, once, and stores it in the Family
// account:  node scripts/family-note-key.mjs
// Run it on the primary jumpbox, after dolphin-labs' apply that makes the container (README, "Family's note key"). A note says what
// Family itself has done about a household (dolphin-labs docs/family/ENCRYPTION-BUILD.md, K2.4). The API holds the key. The
// identity service holds only its public half, which this prints: a setting in dolphin-labs, and no secret.
// The key goes from this process to the AWS CLI's stdin, and the account's credentials to its environment. Neither is ever on a
// command line, in a file or printed. Terraform never has the key: its state would keep it.
//
// A key that is there is left alone. Replacing one, after a leak say, isn't built here. Its order leaves no gap, since the identity
// service takes two public halves at once: (1) the new public half goes in beside the old one, and is deployed there; (2) the new key
// goes into the container, and every API process has it; (3) five minutes later, when no note signed with the old key is good any
// more, the old public half comes out.
import { spawnSync } from "node:child_process";
import { pathToFileURL } from "node:url";
import { aws as secretsManager, newSeedKey, publicHalf } from "./family-identity-stage-key.mjs";

export const CONTAINER = "constellation/nonprod/family-note";
export const NAME = "FAMILY_NOTE_KEY";
const REGION = "us-west-1"; // Family's own (modules/app-account), where the container is
const AT = ["--region", REGION, "--secret-id", CONTAINER];
// Of two runs at once, the later is refused: Secrets Manager takes a second value under one token only if it is the same.
const FIRST = "family-note-key-first-value-stage";
const FORM = /^[A-Za-z0-9_-]{1,32}:[0-9a-f]{64}:[0-9a-f]{64}$/;

const run = (command, args) => spawnSync(command, args, { encoding: "utf8" });

/** `kid:seed:public`, as Family's API takes it, all in hex. */
export function newNoteKey() {
  const key = newSeedKey();
  return `${key}:${publicHalf(key).split(":")[1]}`;
}

/** What the identity service is told of a key: its name and its public half. Null for anything that is not such a key. */
export function told(value) {
  let key;
  try {
    key = JSON.parse(value)[NAME];
  } catch {
    return null;
  }
  if (typeof key !== "string" || !FORM.test(key)) return null;
  const [kid, seed, half] = key.split(":");
  return publicHalf(`${kid}:${seed}`) === `${kid}:${half}` ? `${kid}:${half}` : null;
}

/** The AWS CLI as the administering role in the Family account, or why not. */
export function inFamily(sh = run, secrets = secretsManager) {
  const out = sh("terraform", ["output", "-json", "family_terraform"]);
  let account;
  try {
    account = JSON.parse(out.stdout).account_id;
  } catch {
    account = undefined;
  }
  if (out.status !== 0 || !/^\d{12}$/.test(account ?? ""))
    throw new Error("terraform does not say which account is Family's: run this in the applied checkout of this repository");
  const role = `arn:aws:iam::${account}:role/OrganizationAccountAccessRole`;
  const got = sh("aws", ["sts", "assume-role", "--role-arn", role, "--role-session-name", "family-note-key", "--region", REGION, "--output", "json"]);
  if (got.status !== 0) throw new Error(`no session in the Family account: ${got.stderr.trim()}`);
  let session;
  try {
    session = JSON.parse(got.stdout).Credentials;
  } catch {
    session = null; // said without the answer, which may hold a credential
  }
  if (!session?.SecretAccessKey) throw new Error("no session in the Family account: the answer could not be read");
  const { AccessKeyId, SecretAccessKey, SessionToken } = session;
  const env = { AWS_ACCESS_KEY_ID: AccessKeyId, AWS_SECRET_ACCESS_KEY: SecretAccessKey, AWS_SESSION_TOKEN: SessionToken, AWS_PROFILE: undefined };
  return (args, input) => secrets(args, input, env);
}

const NEXT = (half) => `Its public half, for FAMILY_NOTE_KEYS in dolphin-labs' services/identity/wrangler.jsonc: ${half}`;

/**
 * Makes the key and stores it, unless there is one. Whether there is one is asked without reading it, since the container lets only
 * those read it whom dolphin-labs' settings name, which this role need not be.
 */
export async function make(aws) {
  const held = aws(["describe-secret", ...AT, "--query", "length(keys(VersionIdsToStages || `{}`))", "--output", "text"]);
  if (held.status !== 0 && /ResourceNotFoundException/.test(held.stderr))
    throw new Error(`${CONTAINER} is not there: dolphin-labs' apply of Family's stack makes it first; nothing was made`);
  if (held.status !== 0) throw new Error(`could not read ${CONTAINER}: ${held.stderr.trim()}`);
  if (held.stdout.trim() !== "0") {
    const got = aws(["get-secret-value", ...AT, "--query", "SecretString", "--output", "text"]);
    if (got.status !== 0)
      return `${CONTAINER} already has a value; nothing was made. It can't be read from here, so its public half can't be shown: ${got.stderr.trim()}`;
    const half = told(got.stdout);
    if (!half) throw new Error(`${CONTAINER} holds something that is no note key; nothing was made`);
    return `${CONTAINER} already has its key; nothing was made. ${NEXT(half)}`;
  }
  const value = JSON.stringify({ [NAME]: newNoteKey() });
  const put = aws(
    ["put-secret-value", ...AT, "--client-request-token", FIRST, "--secret-string", "file:///dev/stdin", "--query", "Name", "--output", "text"],
    value,
  );
  if (/ResourceExistsException/.test(put.stderr)) throw new Error(`another run stored a key first, and this one was dropped: ${put.stderr.trim()}`);
  if (/AccessDenied|ValidationException|InvalidParameter|InvalidRequest|ResourceNotFound/.test(put.stderr))
    throw new Error(`the store refused the key, and nothing was stored: ${put.stderr.trim()}`);
  // the answer may be what got lost, and not the key: then this is the only time its public half can be told
  if (put.status !== 0)
    throw new Error(`could not store the key, or could not hear that it was stored: ${put.stderr.trim()}
Run this again. If it then says that there is a value, and nobody else ran it, the value is this key. ${NEXT(told(value))}`);
  return `${CONTAINER}: a new key is stored. ${NEXT(told(value))}`;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    if (process.argv.length > 2) throw new Error("usage: family-note-key.mjs");
    console.log(await make(inFamily()));
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
