// node --test scripts/test-family-note-key.mjs   (AWS and Terraform are stand-ins)
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { webcrypto } from "node:crypto";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { CONTAINER, inFamily, make, NAME, newNoteKey, told } from "./family-note-key.mjs";

const ok = (stdout = "") => ({ status: 0, stdout, stderr: "" });
const failed = (stderr) => ({ status: 254, stdout: "", stderr });
const EMPTY = failed(
  "An error occurred (ResourceNotFoundException) when calling the GetSecretValue operation: Secrets Manager can't find the specified secret value for staging label: AWSCURRENT",
);
const MISSING = failed(
  "An error occurred (ResourceNotFoundException) when calling the GetSecretValue operation: Secrets Manager can't find the specified secret.",
);

test("the key signs what its public half checks, and is new each time", async () => {
  const key = newNoteKey();
  assert.match(key, /^family-stage-\d{4}-\d{2}-\d{2}:[0-9a-f]{64}:[0-9a-f]{64}$/);
  const [kid, seed, half] = key.split(":");
  const sign = await webcrypto.subtle.importKey("pkcs8", Buffer.from(`302e020100300506032b657004220420${seed}`, "hex"), "Ed25519", false, ["sign"]);
  const check = await webcrypto.subtle.importKey("raw", Buffer.from(half, "hex"), "Ed25519", false, ["verify"]);
  const text = Buffer.from("example");
  assert.ok(await webcrypto.subtle.verify("Ed25519", check, await webcrypto.subtle.sign("Ed25519", sign, text), text));
  assert.equal(told(JSON.stringify({ [NAME]: key })), `${kid}:${half}`);
  assert.notEqual(newNoteKey(), key);
});

test("into an empty container it goes once, on stdin, and only its public half is shown", async () => {
  const calls = [];
  const said = await make((args, input) => (calls.push([args, input]), args[0] === "get-secret-value" ? EMPTY : ok()));
  assert.deepEqual(calls.map(([args]) => args[0]), ["get-secret-value", "put-secret-value"]);
  const [args, input] = calls[1];
  assert.ok(args.includes(CONTAINER) && args.includes("file:///dev/stdin"));
  assert.match(args[args.indexOf("--client-request-token") + 1], /^[a-z-]{32,64}$/);
  assert.deepEqual(Object.keys(JSON.parse(input)), [NAME]);
  const [, seed, half] = JSON.parse(input)[NAME].split(":");
  assert.equal(JSON.stringify([calls[0], args, said]).includes(seed), false);
  assert.ok(said.includes(half));
});

test("a key that is there stays, and nothing is made where it can't be stored; no refusal shows a value", async () => {
  const key = newNoteKey();
  const [kid, seed, half] = key.split(":");
  const other = newNoteKey().split(":")[2];
  for (const [answer, outcome] of [
    [ok(`${JSON.stringify({ [NAME]: key })}\n`), new RegExp(`already has its key; nothing was made.*${half}$`)],
    [ok(JSON.stringify({ [NAME]: `${kid}:${seed}` })), /is no note key/],
    // a public half that is another key's
    [ok(JSON.stringify({ [NAME]: `${kid}:${seed}:${other}` })), /is no note key/],
    [ok(`not json ${seed}`), /is no note key/],
    [ok("null"), /is no note key/],
    [MISSING, /is not there: dolphin-labs' apply/],
    [failed("AccessDeniedException"), /could not read .*AccessDenied/],
  ]) {
    const calls = [];
    const said = await make((args) => (calls.push(args[0]), answer)).catch((e) => e.message);
    assert.match(said, outcome);
    assert.equal(said.includes(seed), false);
    assert.deepEqual(calls, ["get-secret-value"]);
  }
  await assert.rejects(
    make((args) => (args[0] === "get-secret-value" ? EMPTY : failed("example refusal"))),
    /could not store the key: example refusal/,
  );
});

test("it works in the Family account alone, with credentials in the environment and never as arguments", () => {
  const session = { Credentials: { AccessKeyId: "example-id", SecretAccessKey: "example-secret", SessionToken: "example-session" } };
  const calls = [];
  const sh = (command, args, more) => {
    calls.push([command, args, more]);
    if (command === "terraform") return ok('{"account_id":"111122223333"}');
    return args[0] === "sts" ? ok(JSON.stringify(session)) : ok("example");
  };
  assert.equal(inFamily(sh)(["get-secret-value"], "example-input").stdout, "example");
  assert.ok(calls[1][1].includes("arn:aws:iam::111122223333:role/OrganizationAccountAccessRole"));
  const [command, args, { input, env }] = calls[2];
  assert.deepEqual([command, args, input], ["aws", ["secretsmanager", "get-secret-value"], "example-input"]);
  assert.deepEqual(env, {
    AWS_ACCESS_KEY_ID: "example-id",
    AWS_SECRET_ACCESS_KEY: "example-secret",
    AWS_SESSION_TOKEN: "example-session",
    AWS_PROFILE: undefined,
  });
  assert.equal(JSON.stringify(calls.map(([c, a]) => [c, a])).includes("example-secret"), false);
  for (const answer of [failed("no state"), ok("{}"), ok("not json"), ok('{"account_id":"1"}')])
    assert.throws(() => inFamily(() => answer), /does not say which account/);
  assert.throws(() => inFamily((c) => (c === "terraform" ? ok('{"account_id":"111122223333"}') : failed("denied"))), /no session .*denied/);
});

test("an argument stops it before anything is read", () => {
  const file = fileURLToPath(new URL("./family-note-key.mjs", import.meta.url));
  const { status, stderr } = spawnSync(process.execPath, [file, "--help"], { encoding: "utf8", env: { PATH: "/nonexistent" } });
  assert.deepEqual([status, stderr.trim()], [1, "usage: family-note-key.mjs"]);
});
