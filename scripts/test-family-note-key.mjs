// node --test scripts/test-family-note-key.mjs   (AWS and Terraform are stand-ins)
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { webcrypto } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { ACCESS_CONTAINER, accessToken, CONTAINER, inFamily, make as makeWith, NAME, newNoteKey, told } from "./family-note-key.mjs";

const TOKEN = { FAMILY_DIRECTORY_ACCESS_ID: "0123456789abcdef.access", FAMILY_DIRECTORY_ACCESS_SECRET: "example-half-".padEnd(64, "0") };
const make = (aws) => makeWith(aws, TOKEN);
/** The answer to a read of the container: its version and what it holds. */
const version = (value, id = "example-version") => ok(JSON.stringify([id, typeof value === "string" ? value : JSON.stringify(value)]));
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

test("into an empty container it goes once with the token, on stdin, and only its public half is shown", async () => {
  const calls = [];
  const said = await make((args, input) => (calls.push([args, input]), args[0] === "describe-secret" ? ok("0\n") : ok()));
  assert.deepEqual(calls.map(([args]) => args[0]), ["describe-secret", "put-secret-value"]);
  const [args, input] = calls[1];
  assert.ok(args.includes(CONTAINER) && args.includes("file:///dev/stdin"));
  assert.match(args[args.indexOf("--client-request-token") + 1], /^[a-z-]{32,64}$/);
  const { [NAME]: key, ...token } = JSON.parse(input);
  assert.deepEqual(token, TOKEN);
  assert.ok(told(JSON.stringify({ [NAME]: key })));
  const [, seed, half] = JSON.parse(input)[NAME].split(":");
  for (const secret of [seed, TOKEN.FAMILY_DIRECTORY_ACCESS_SECRET]) assert.equal(JSON.stringify([calls[0], args, said]).includes(secret), false);
  assert.ok(said.includes(half));
});

test("a key that is there stays, and nothing is made where it can't be stored; no refusal shows a value", async () => {
  const key = newNoteKey();
  const [kid, seed, half] = key.split(":");
  const other = newNoteKey().split(":")[2];
  for (const [answer, outcome] of [
    [version({ [NAME]: key, ...TOKEN }), new RegExp(`already has its key and this token; nothing was changed.*${half}$`)],
    [version({ [NAME]: `${kid}:${seed}` }), /is no note key/],
    // a public half that is another key's
    [version({ [NAME]: `${kid}:${seed}:${other}`, ...TOKEN }), /is no note key/],
    [version(`not json ${seed}`), /is no note key/],
    [version("null"), /is no note key/],
    [ok(`not json ${seed}`), /is no note key/],
    [failed("AccessDeniedException"), /may not read it.*nothing was changed[^]*AccessDenied/],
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
  assert.match(said, /could not store it, or could not hear.*example timeout/);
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
  assert.match(second, /another run was first/);
  assert.equal(second.includes(told(sent)), false);
});

test("what is there stays: the token is added beside the key, a newer one takes its place, and another field is kept", async () => {
  const key = newNoteKey();
  const old = { FAMILY_DIRECTORY_ACCESS_ID: "fedcba9876543210.access", FAMILY_DIRECTORY_ACCESS_SECRET: "x".repeat(64) };
  const once = [];
  for (const [value, id] of [
    [{ [NAME]: key }, "one"],
    [{ [NAME]: key, OTHER: "kept" }, "one"],
    [{ [NAME]: key, OTHER: "kept", ...old }, "two"],
    [{ ...old }, "two"], // the token alone: the key is made beside it
  ]) {
    let sent;
    const said = await make((args, input) => {
      if (args[0] === "describe-secret") return ok("1");
      if (args[0] === "get-secret-value") return version(value, id);
      once.push(args[args.indexOf("--client-request-token") + 1]);
      return (sent = JSON.parse(input)), ok();
    });
    const { [NAME]: now, ...rest } = sent;
    assert.deepEqual(rest, { ...(value.OTHER ? { OTHER: "kept" } : {}), ...TOKEN });
    if (value[NAME]) assert.equal(now, key);
    assert.ok(said.includes(told(JSON.stringify(sent))));
    assert.match(said, value[NAME] ? /beside the key, which stays as it was/ : /a new key is stored/);
    for (const secret of [now.split(":")[1], TOKEN.FAMILY_DIRECTORY_ACCESS_SECRET]) assert.equal(said.includes(secret), false);
  }
  // two runs from the same version give the store one and the same token, so that it refuses the second
  assert.match(once[0], /^[0-9a-f]{64}$/);
  assert.deepEqual([once[0] === once[1], once[1] === once[2], once[2] === once[3]], [true, false, true]);
});

test("the token is read in this account, whole or not at all, and no refusal shows a half", () => {
  let asked;
  assert.deepEqual(accessToken((args) => ((asked = args), ok(JSON.stringify(TOKEN)))), TOKEN);
  assert.ok(asked.includes(ACCESS_CONTAINER));
  const { FAMILY_DIRECTORY_ACCESS_ID: id, FAMILY_DIRECTORY_ACCESS_SECRET: secret } = TOKEN;
  for (const [answer, outcome] of [
    [MISSING, /could not read .*which the apply of this repository makes; nothing was made/],
    [ok(JSON.stringify({ FAMILY_DIRECTORY_ACCESS_SECRET: secret })), /both halves/],
    [ok(JSON.stringify({ FAMILY_DIRECTORY_ACCESS_ID: id })), /both halves/],
    [ok(JSON.stringify({ ...TOKEN, FAMILY_DIRECTORY_ACCESS_SECRET: `${secret}\n` })), /both halves/],
    [ok(JSON.stringify({ ...TOKEN, FAMILY_DIRECTORY_ACCESS_ID: secret })), /both halves/],
    [ok(`not json ${secret}`), /both halves/],
    [ok("null"), /both halves/],
  ])
    assert.throws(() => accessToken(() => answer), (e) => outcome.test(e.message) && !e.message.includes(secret));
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
  "secretsmanager get-secret-value")
    [ -z "$NO_TOKEN" ] || { echo ResourceNotFoundException >&2; exit 254; }
    printf '%s' "$AWS_PROFILE" > "${dir}/reader"; echo '${JSON.stringify(TOKEN)}' ;;
  "secretsmanager put-secret-value")
    printf '%s %s' "$AWS_SECRET_ACCESS_KEY" "\${AWS_PROFILE-none}" > "${dir}/who"
    python3 -c 'import sys; sys.stdout.write(open("/dev/stdin").read())' > "${dir}/value" ;;
esac
`;
  fs.writeFileSync(path.join(dir, "aws"), stub, { mode: 0o755 });
  fs.writeFileSync(path.join(dir, "terraform"), `#!/bin/sh\necho '{"account_id":"111122223333"}'\n`, { mode: 0o755 });
  const file = fileURLToPath(new URL("./family-note-key.mjs", import.meta.url));
  const env = { ...process.env, PATH: `${dir}:${process.env.PATH}`, AWS_PROFILE: "example-profile" };
  // without the token nothing is made: whatever goes in first can't be added to
  const without = spawnSync(process.execPath, [file], { encoding: "utf8", env: { ...env, NO_TOKEN: "1" } });
  assert.equal(without.status, 1);
  assert.match(without.stderr, /directory-access.*nothing was made/);
  assert.equal(fs.existsSync(path.join(dir, "value")), false);
  const r = spawnSync(process.execPath, [file], { encoding: "utf8", env });
  assert.equal(r.status, 0, r.stderr);
  assert.equal(fs.readFileSync(path.join(dir, "who"), "utf8"), "example-secret none");
  assert.equal(fs.readFileSync(path.join(dir, "reader"), "utf8"), "example-profile"); // the token is this account's own
  const value = fs.readFileSync(path.join(dir, "value"), "utf8");
  const { [NAME]: _, ...token } = JSON.parse(value);
  assert.deepEqual(token, TOKEN);
  const [, seed, half] = JSON.parse(value)[NAME].split(":");
  assert.ok(told(value) && r.stdout.includes(half));
  const shown = r.stdout + r.stderr + fs.readFileSync(path.join(dir, "args"), "utf8");
  for (const secret of [seed, "example-secret", TOKEN.FAMILY_DIRECTORY_ACCESS_SECRET]) assert.equal(shown.includes(secret), false);
});
