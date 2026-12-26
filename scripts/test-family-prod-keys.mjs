// node --test scripts/test-family-prod-keys.mjs   (AWS is a stand-in)
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { webcrypto } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { inProduction, KEYS, make, newPair } from "./family-prod-keys.mjs";

const ok = (stdout = "") => ({ status: 0, stdout, stderr: "" });
const failed = (stderr) => ({ status: 254, stdout: "", stderr });
const FILE = fileURLToPath(new URL("./family-prod-keys.mjs", import.meta.url));

test("a pair's halves belong together, and each is new", async () => {
  const pair = newPair();
  assert.match(pair, /^[0-9a-f]{64}:[0-9a-f]{64}$/);
  const [seed, half] = pair.split(":");
  const sign = await webcrypto.subtle.importKey("pkcs8", Buffer.from(`302e020100300506032b657004220420${seed}`, "hex"), "Ed25519", false, ["sign"]);
  const check = await webcrypto.subtle.importKey("raw", Buffer.from(half, "hex"), "Ed25519", false, ["verify"]);
  const text = Buffer.from("example");
  assert.ok(await webcrypto.subtle.verify("Ed25519", check, await webcrypto.subtle.sign("Ed25519", sign, text), text));
  assert.notEqual(newPair(), pair);
});

for (const which of ["note", "token"])
  test(`${which}: into its own empty container once, on stdin, and nothing secret is said`, async () => {
    const { container, name } = KEYS[which];
    const calls = [];
    const said = await make(which, (args, input) => (calls.push([args, input]), args[0] === "describe-secret" ? ok("0\n") : ok()));
    assert.deepEqual(calls.map(([args]) => args[0]), ["describe-secret", "put-secret-value"]);
    for (const [args] of calls) assert.equal(args[args.indexOf("--secret-id") + 1], container);
    const [args, input] = calls[1];
    assert.ok(args.includes("file:///dev/stdin"));
    assert.match(args[args.indexOf("--client-request-token") + 1], /^[a-z-]{32,64}$/);
    const held = JSON.parse(input);
    assert.deepEqual(Object.keys(held), [name]);
    const parts = held[name].split(":");
    const [seed, half] = parts.slice(-2);
    assert.match(held[name], which === "note" ? /^family-prod-note-\d{4}-\d\d-\d\d:[0-9a-f]{64}:[0-9a-f]{64}$/ : /^[0-9a-f]{64}:[0-9a-f]{64}$/);
    assert.equal(JSON.stringify([calls[0], args, said]).includes(seed), false);
    assert.equal(said.includes(`${parts[0]}:${half}`), which === "note");
  });

test("the two never share a container, a name or a first token", () => {
  for (const k of ["container", "name", "first"]) assert.notEqual(KEYS.note[k], KEYS.token[k]);
  for (const { container } of Object.values(KEYS)) assert.match(container, /^constellation\/prod\//);
});

test("what is there stays and is not read; a refusal makes nothing and shows no key", async () => {
  for (const which of ["note", "token"]) {
    const calls = [];
    assert.match(await make(which, (args) => (calls.push(args[0]), ok("1\n"))), /already has a value; nothing was made/);
    assert.deepEqual(calls, ["describe-secret"]);
    for (const [answer, outcome] of [
      [failed("ResourceNotFoundException"), /is not there: the first apply/],
      [failed("AccessDeniedException"), /could not read .* nothing was made/],
    ])
      await assert.rejects(make(which, () => answer), outcome);
    for (const [error, outcome, tells] of [
      ["example ResourceExistsException", /another run stored a key first/, false],
      ["example AccessDeniedException", /nothing was stored/, false],
      ["example timeout", /could not hear that it was stored/, which === "note"],
    ]) {
      let sent;
      const store = (args, input) => (args[0] === "describe-secret" ? ok("0") : ((sent = input), failed(error)));
      const said = await make(which, store).then(() => assert.fail("it said that the key is stored"), (e) => e.message);
      assert.match(said, outcome);
      const [seed, half] = JSON.parse(sent)[KEYS[which].name].split(":").slice(-2);
      assert.equal(said.includes(seed), false);
      assert.equal(said.includes(half), tells);
    }
  }
});

test("it works in production's account alone, with credentials in the environment and never as arguments", () => {
  const session = { Credentials: { AccessKeyId: "example-id", SecretAccessKey: "example-secret", SessionToken: "example-session" } };
  const calls = [];
  const sh = (command, args) => (calls.push([command, args]), ok(args[0] === "ssm" ? '{"account_id":"111122223333"}' : JSON.stringify(session)));
  let env;
  const secrets = (args, input, with_) => ((env = with_), ok(`${args} ${input}`));
  assert.equal(inProduction(sh, secrets)(["describe-secret"], "example-input").stdout, "describe-secret example-input");
  assert.ok(calls[0][1].includes("/infra/family-prod"));
  assert.ok(calls[1][1].includes("arn:aws:iam::111122223333:role/FamilyAccountBootstrapRole"));
  assert.deepEqual(env, {
    AWS_ACCESS_KEY_ID: "example-id",
    AWS_SECRET_ACCESS_KEY: "example-secret",
    AWS_SESSION_TOKEN: "example-session",
    AWS_PROFILE: undefined,
    AWS_DEFAULT_PROFILE: undefined,
    AWS_CONFIG_FILE: "/dev/null",
    AWS_SHARED_CREDENTIALS_FILE: "/dev/null",
  });
  assert.equal(JSON.stringify(calls).includes("example-secret"), false);
  const half = JSON.stringify({ Credentials: { AccessKeyId: "example-id", SecretAccessKey: "example-secret" } });
  for (const answer of ["example-secret {", '{"Credentials":null}', half])
    assert.throws(
      () => inProduction((_, args) => ok(args[0] === "ssm" ? '{"account_id":"111122223333"}' : answer)),
      (e) => /could not be read/.test(e.message) && !e.message.includes("example-secret"),
    );
  for (const answer of [failed("no parameter"), ok("{}"), ok("not json"), ok('{"account_id":"1"}')])
    assert.throws(() => inProduction(() => answer), /does not say which account/);
  assert.throws(() => inProduction((_, args) => (args[0] === "ssm" ? ok('{"account_id":"111122223333"}') : failed("denied"))), /no session .*denied/);
});

test("anything but one of the two words stops it before anything is read", () => {
  for (const args of [[], ["--help"], ["toString"], ["note", "token"]]) {
    const { status, stderr } = spawnSync(process.execPath, [FILE, ...args], { encoding: "utf8", env: { PATH: "/nonexistent" } });
    assert.deepEqual([status, stderr.trim()], [1, "usage: family-prod-keys.mjs note|token"]);
  }
});

test("run as it is on the jumpbox, the CLI can open its stdin, in production's account, gets the whole value, and writes none of it down", (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "family-prod-keys-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  // opens /dev/stdin by name, as the AWS CLI does for file:///dev/stdin
  const stub = `#!/bin/sh
printf '%s\\n' "$*" >> "${dir}/args"
case "$1 $2" in
  "ssm get-parameter") echo '{"account_id":"111122223333"}' ;;
  "sts assume-role") echo '{"Credentials":{"AccessKeyId":"example-id","SecretAccessKey":"example-secret","SessionToken":"example-session"}}' ;;
  "secretsmanager describe-secret") echo 0 ;;
  "secretsmanager put-secret-value")
    printf '%s %s %s' "$AWS_SECRET_ACCESS_KEY" "\${AWS_PROFILE-none}" "\${AWS_DEFAULT_PROFILE-none}" > "${dir}/who"
    python3 -c 'import sys; sys.stdout.write(open("/dev/stdin").read())' > "${dir}/value"
    # as the CLI keeps its history, where a config file asks for it
    if grep -q 'cli_history = enabled' "\${AWS_CONFIG_FILE-$HOME/.aws/config}"; then cp "${dir}/value" "$HOME/.aws/cli-history"; fi ;;
esac
`;
  fs.writeFileSync(path.join(dir, "aws"), stub, { mode: 0o755 });
  const home = path.join(dir, "home");
  fs.mkdirSync(path.join(home, ".aws"), { recursive: true });
  fs.writeFileSync(path.join(home, ".aws/config"), "[default]\ncli_history = enabled\n");
  const { AWS_CONFIG_FILE: _, ...clean } = process.env;
  const env = { ...clean, HOME: home, PATH: `${dir}:${process.env.PATH}`, AWS_PROFILE: "example-profile", AWS_DEFAULT_PROFILE: "example-profile" };
  const { status, stdout, stderr } = spawnSync(process.execPath, [FILE, "note"], { encoding: "utf8", env });
  assert.equal(status, 0, stderr);
  const value = JSON.parse(fs.readFileSync(path.join(dir, "value"), "utf8")).FAMILY_NOTE_KEY;
  const [kid, seed, half] = value.split(":");
  assert.equal(fs.readFileSync(path.join(dir, "who"), "utf8"), "example-secret none none");
  assert.ok(stdout.includes(`${kid}:${half}`));
  assert.deepEqual(fs.readdirSync(path.join(home, ".aws")), ["config"]);
  assert.equal(`${stdout}${stderr}${fs.readFileSync(path.join(dir, "args"), "utf8")}`.includes(seed), false);
});
