// node --test scripts/test-family-note-key.mjs   (AWS and Terraform are stand-ins)
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { webcrypto } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { CONTAINER, inFamily, make, NAME, newNoteKey, told } from "./family-note-key.mjs";

const ok = (stdout = "") => ({ status: 0, stdout, stderr: "" });
const failed = (stderr) => ({ status: 254, stdout: "", stderr });
const MISSING = failed(
  "An error occurred (ResourceNotFoundException) when calling the DescribeSecret operation: Secrets Manager can't find the specified secret.",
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
  const said = await make((args, input) => (calls.push([args, input]), args[0] === "describe-secret" ? ok("0\n") : ok()));
  assert.deepEqual(calls.map(([args]) => args[0]), ["describe-secret", "put-secret-value"]);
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
    [failed("AccessDeniedException"), /already has a value; nothing was made.*can't be shown: AccessDenied/],
  ]) {
    const calls = [];
    const said = await make((args) => (calls.push(args[0]), args[0] === "describe-secret" ? ok("1\n") : answer)).catch((e) => e.message);
    assert.match(said, outcome);
    assert.equal(said.includes(seed), false);
    assert.deepEqual(calls, ["describe-secret", "get-secret-value"]);
  }
  for (const [answer, outcome] of [
    [MISSING, /is not there: dolphin-labs' apply/],
    [failed("AccessDeniedException"), /could not read .*AccessDenied/],
  ]) {
    const calls = [];
    await assert.rejects(make((args) => (calls.push(args[0]), answer)), outcome);
    assert.deepEqual(calls, ["describe-secret"]);
  }
  // stored or not, nobody could learn its public half later: it is told now, and nothing else of the key
  let sent;
  const lost = (args, input) => (args[0] === "describe-secret" ? ok("0") : ((sent = input), failed("example timeout")));
  const said = await make(lost).then(() => assert.fail("it said that the key is stored"), (e) => e.message);
  assert.match(said, /could not store the key, or could not hear.*example timeout/);
  assert.ok(said.includes(told(sent)));
  assert.equal(said.includes(JSON.parse(sent)[NAME].split(":")[1]), false);
  // refused outright: that key is nowhere either
  const denied = (args, input) => (args[0] === "describe-secret" ? ok("0") : ((sent = input), failed("example AccessDeniedException")));
  const none = await make(denied).then(() => assert.fail("it said that the key is stored"), (e) => e.message);
  assert.match(none, /nothing was stored/);
  assert.equal(none.includes(told(sent)), false);
  // refused since another run was first: this key is nowhere, and its public half would mislead
  const beaten = (args, input) => (args[0] === "describe-secret" ? ok("0") : ((sent = input), failed("example ResourceExistsException")));
  const second = await make(beaten).then(() => assert.fail("it said that the key is stored"), (e) => e.message);
  assert.match(second, /another run stored a key first/);
  assert.equal(second.includes(told(sent)), false);
});

test("it works in the Family account alone, with credentials in the environment and never as arguments", () => {
  const session = { Credentials: { AccessKeyId: "example-id", SecretAccessKey: "example-secret", SessionToken: "example-session" } };
  const calls = [];
  const sh = (command, args) => {
    calls.push([command, args]);
    return ok(command === "terraform" ? '{"account_id":"111122223333"}' : JSON.stringify(session));
  };
  let env;
  const secrets = (args, input, with_) => ((env = with_), ok(`${args} ${input}`));
  assert.equal(inFamily(sh, secrets)(["get-secret-value"], "example-input").stdout, "get-secret-value example-input");
  assert.ok(calls[1][1].includes("arn:aws:iam::111122223333:role/OrganizationAccountAccessRole"));
  assert.deepEqual(env, {
    AWS_ACCESS_KEY_ID: "example-id",
    AWS_SECRET_ACCESS_KEY: "example-secret",
    AWS_SESSION_TOKEN: "example-session",
    AWS_PROFILE: undefined,
  });
  assert.equal(JSON.stringify(calls).includes("example-secret"), false);
  for (const answer of ["example-secret {", '{"Credentials":null}'])
    assert.throws(
      () => inFamily((c) => ok(c === "terraform" ? '{"account_id":"111122223333"}' : answer)),
      (e) => /could not be read/.test(e.message) && !e.message.includes("example-secret"),
    );
  for (const answer of [failed("no state"), ok("{}"), ok("not json"), ok('{"account_id":"1"}')])
    assert.throws(() => inFamily(() => answer), /does not say which account/);
  assert.throws(() => inFamily((c) => (c === "terraform" ? ok('{"account_id":"111122223333"}') : failed("denied"))), /no session .*denied/);
});

test("an argument stops it before anything is read", () => {
  const file = fileURLToPath(new URL("./family-note-key.mjs", import.meta.url));
  const { status, stderr } = spawnSync(process.execPath, [file, "--help"], { encoding: "utf8", env: { PATH: "/nonexistent" } });
  assert.deepEqual([status, stderr.trim()], [1, "usage: family-note-key.mjs"]);
});

test("run as it is on the jumpbox, the CLI can open its stdin, in the Family account, and gets the whole value", (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "family-note-key-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  // opens /dev/stdin by name, as the AWS CLI does for file:///dev/stdin
  const stub = `#!/bin/sh
printf '%s\\n' "$*" >> "${dir}/args"
case "$1 $2" in
  "sts assume-role") echo '{"Credentials":{"AccessKeyId":"example-id","SecretAccessKey":"example-secret","SessionToken":"example-session"}}' ;;
  "secretsmanager describe-secret") echo 0 ;;
  "secretsmanager put-secret-value")
    printf '%s %s' "$AWS_SECRET_ACCESS_KEY" "\${AWS_PROFILE-none}" > "${dir}/who"
    python3 -c 'import sys; sys.stdout.write(open("/dev/stdin").read())' > "${dir}/value" ;;
esac
`;
  fs.writeFileSync(path.join(dir, "aws"), stub, { mode: 0o755 });
  fs.writeFileSync(path.join(dir, "terraform"), `#!/bin/sh\necho '{"account_id":"111122223333"}'\n`, { mode: 0o755 });
  const file = fileURLToPath(new URL("./family-note-key.mjs", import.meta.url));
  const env = { ...process.env, PATH: `${dir}:${process.env.PATH}`, AWS_PROFILE: "example-profile" };
  const r = spawnSync(process.execPath, [file], { encoding: "utf8", env });
  assert.equal(r.status, 0, r.stderr);
  assert.equal(fs.readFileSync(path.join(dir, "who"), "utf8"), "example-secret none");
  const value = fs.readFileSync(path.join(dir, "value"), "utf8");
  const [, seed, half] = JSON.parse(value)[NAME].split(":");
  assert.ok(told(value) && r.stdout.includes(half));
  const shown = r.stdout + r.stderr + fs.readFileSync(path.join(dir, "args"), "utf8");
  for (const secret of [seed, "example-secret"]) assert.equal(shown.includes(secret), false);
});
