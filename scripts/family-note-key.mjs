// Makes the key that Family's staging API signs its notes to the identity service with, once, and stores it in the Family
// account, together with the Access token by which that API reaches the service (family-directory-access.tf):
//   node scripts/family-note-key.mjs
// Run it on the primary jumpbox, after dolphin-labs' apply that makes the container (README, "Family's note key"). A note says what
// Family itself has done about a household (dolphin-labs docs/family/ENCRYPTION-BUILD.md, K2.4). The API holds the key. The
// identity service holds only its public half, which this prints: a setting in dolphin-labs, and no secret.
// Both go in ONE write, the first. Only dolphin-labs' own roles read that container, so whoever wants to add something later has to be
// let read it first: a value is always written whole. Where this role may read it, what is missing is added and the key stays.
// The key goes from this process to the AWS CLI's stdin, and the account's credentials to its environment. Neither is ever on a
// command line, in a file or printed. Terraform never has the key: its state would keep it.
//
// A key that is there is left alone. Replacing one, after a leak say, isn't built here. Its order leaves no gap, since the identity
// service takes two public halves at once: (1) the new public half goes in beside the old one, and is deployed there; (2) the new key
// goes into the container, and every API process has it; (3) five minutes later, when no note signed with the old key is good any
// more, the old public half comes out.
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { pathToFileURL } from "node:url";
import { aws as secretsManager, newSeedKey, publicHalf } from "./family-identity-stage-key.mjs";

export const CONTAINER = "constellation/nonprod/family-note";
export const NAME = "FAMILY_NOTE_KEY";
const REGION = "us-west-1"; // Family's own (modules/app-account), where the container is
const AT = ["--region", REGION, "--secret-id", CONTAINER];
// Of two runs at once, the later is refused: Secrets Manager takes a second value under one token only if it is the same.
const FIRST = "family-note-key-first-value-stage";
// Where Terraform puts the token, in this account, and the two names in it, which are also Family's own
export const ACCESS_CONTAINER = "family-stage/directory-access";
const ACCESS = { FAMILY_DIRECTORY_ACCESS_ID: /^[\x21-\x7e]{8,200}\.access$/, FAMILY_DIRECTORY_ACCESS_SECRET: /^[\x21-\x7e]{32,200}$/ };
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

/** The Access token as Terraform wrote it, both halves or an error that shows neither. */
export function accessToken(aws = secretsManager) {
  const got = aws(["get-secret-value", "--region", REGION, "--secret-id", ACCESS_CONTAINER, "--query", "SecretString", "--output", "text"]);
  if (got.status !== 0)
    throw new Error(`could not read ${ACCESS_CONTAINER}, which the apply of this repository makes; nothing was made: ${got.stderr.trim()}`);
  let held;
  try {
    held = JSON.parse(got.stdout);
  } catch {
    held = null;
  }
  const names = Object.keys(ACCESS);
  if (!names.every((n) => typeof held?.[n] === "string" && ACCESS[n].test(held[n])))
    throw new Error(`${ACCESS_CONTAINER} does not hold both halves of the token; nothing was made`);
  return Object.fromEntries(names.map((n) => [n, held[n]]));
}

const NEXT = (half) => `Its public half, for FAMILY_NOTE_KEYS in dolphin-labs' services/identity/wrangler.jsonc: ${half}`;

/** What the container holds and which version that is, or null for nothing. Whether there is something is asked without reading it. */
function held(aws) {
  const some = aws(["describe-secret", ...AT, "--query", "length(keys(VersionIdsToStages || `{}`))", "--output", "text"]);
  if (some.status !== 0 && /ResourceNotFoundException/.test(some.stderr))
    throw new Error(`${CONTAINER} is not there: dolphin-labs' apply of Family's stack makes it first; nothing was made`);
  if (some.status !== 0) throw new Error(`could not read ${CONTAINER}: ${some.stderr.trim()}`);
  if (some.stdout.trim() === "0") return null;
  const got = aws(["get-secret-value", ...AT, "--query", "[VersionId,SecretString]", "--output", "json"]);
  if (got.status !== 0)
    throw new Error(`${CONTAINER} already has a value, and this role may not read it. So nothing can be added without losing what is there, and nothing was changed.
Is it from a run of this script? Then both are in it. If not, dolphin-labs' stack has to let this role read this one secret first: ${got.stderr.trim()}`);
  let version, value;
  try {
    const [id, text] = JSON.parse(got.stdout);
    [version, value] = [id, JSON.parse(text)];
  } catch {
    value = null; // said without the answer, which holds the key
  }
  if (typeof version !== "string" || typeof value !== "object" || value === null || (value[NAME] !== undefined && !told(JSON.stringify(value))))
    throw new Error(`${CONTAINER} holds something that is no note key; nothing was made`);
  return { version, value };
}

/** Makes the key unless there is one, puts the token's two halves beside it, and leaves whatever else is there. */
export async function make(aws, token) {
  const now = held(aws);
  const key = now?.value[NAME];
  if (key && Object.keys(token).every((n) => now.value[n] === token[n]))
    return `${CONTAINER} already has its key and this token; nothing was changed. ${NEXT(told(JSON.stringify(now.value)))}`;
  const value = JSON.stringify({ ...now?.value, [NAME]: key ?? newNoteKey(), ...token });
  // Of two runs that start from the same version, Secrets Manager refuses the later: it takes a second value under one token only if it
  // is the same.
  const once = now ? createHash("sha256").update(`family-note after ${now.version}`).digest("hex") : FIRST;
  const put = aws(
    ["put-secret-value", ...AT, "--client-request-token", once, "--secret-string", "file:///dev/stdin", "--query", "Name", "--output", "text"],
    value,
  );
  if (/ResourceExistsException/.test(put.stderr)) throw new Error(`another run was first, and what this one had was dropped: ${put.stderr.trim()}`);
  if (/AccessDenied|ValidationException|InvalidParameter|InvalidRequest|ResourceNotFound/.test(put.stderr))
    throw new Error(`the store refused it, and nothing was stored: ${put.stderr.trim()}`);
  // the answer may be what got lost, and not the value: then this is the only time a new key's public half can be told
  if (put.status !== 0)
    throw new Error(`could not store it, or could not hear that it was stored: ${put.stderr.trim()}
Run this again. If it then says that there is a value, and nobody else ran it, the value is this one. ${NEXT(told(value))}`);
  return `${CONTAINER}: ${key ? "the token is stored beside the key, which stays as it was" : "a new key is stored, and the token beside it"}. ${NEXT(told(value))}`;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    if (process.argv.length > 2) throw new Error("usage: family-note-key.mjs");
    const token = accessToken();
    console.log(await make(inFamily(), token));
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
