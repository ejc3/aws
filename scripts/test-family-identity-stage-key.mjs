// scripts/family-identity-stage-key.mjs against a stand-in for the AWS CLI: one key, made once, in the service's format,
// never on a command line or in what it says.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { webcrypto } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { ADDED, add, CONTAINER, make, newSeedKey, newValue, publicHalf, tooEarly } from "./family-identity-stage-key.mjs";

const ok = (stdout = "") => ({ status: 0, stdout, stderr: "" });
const NOW = () => null;
const failed = (stderr) => ({ status: 254, stdout: "", stderr });

test("the value is one P-256 key that signs, under the one name the Worker takes", async () => {
  const value = JSON.parse(await newValue());
  assert.deepEqual(Object.keys(value), ["AWS_FEDERATION_SIGNING_KEYS"]);
  const keys = JSON.parse(value.AWS_FEDERATION_SIGNING_KEYS);
  assert.equal(keys.length, 1);
  assert.deepEqual(Object.keys(keys[0]), ["kid", "jwk"]);
  assert.match(keys[0].kid, /^family-stage-\d{4}-\d{2}-\d{2}$/);
  const { jwk } = keys[0];
  assert.deepEqual(Object.keys(jwk), ["kty", "crv", "x", "y", "d"]);
  const alg = { name: "ECDSA", namedCurve: "P-256" };
  const how = { name: "ECDSA", hash: "SHA-256" };
  const key = await webcrypto.subtle.importKey("jwk", jwk, alg, false, ["sign"]);
  const { d: _private, ...pub } = jwk;
  const verify = await webcrypto.subtle.importKey("jwk", pub, alg, false, ["verify"]);
  const text = new TextEncoder().encode("example");
  assert.ok(await webcrypto.subtle.verify(how, verify, await webcrypto.subtle.sign(how, key, text), text));
  assert.notEqual(jwk.d, JSON.parse(JSON.parse(await newValue()).AWS_FEDERATION_SIGNING_KEYS)[0].jwk.d);
});

test("an empty container gets the key on stdin, and neither the command line nor the message has it", async () => {
  const calls = [];
  const said = await make((args, input) => (calls.push([args, input]), ok("0\n")));
  assert.deepEqual(calls.map(([args]) => args[0]), ["describe-secret", "put-secret-value"]);
  for (const [args] of calls) assert.ok(args.includes(CONTAINER));
  const [args, input] = calls[1];
  assert.ok(args.includes("file:///dev/stdin"));
  // the same token every time: of two runs at once, Secrets Manager refuses the second
  assert.match(args[args.indexOf("--client-request-token") + 1], /^[a-z-]{32,64}$/);
  const { d } = JSON.parse(JSON.parse(input).AWS_FEDERATION_SIGNING_KEYS)[0].jwk;
  assert.equal(JSON.stringify([calls[0], args, said]).includes(d), false);
});

test("a container with a value is left alone, and a failure stores nothing or says so", async () => {
  for (const [answer, outcome] of [
    [ok("1\n"), /already has a value/],
    [ok("2\n"), /already has a value/],
    [ok(""), /already has a value/],
  ]) {
    const calls = [];
    assert.match(await make((args) => (calls.push(args[0]), answer)), outcome);
    assert.deepEqual(calls, ["describe-secret"]);
  }
  const denied = [];
  await assert.rejects(make((args) => (denied.push(args[0]), failed("AccessDeniedException"))), /could not read .*AccessDenied/);
  assert.deepEqual(denied, ["describe-secret"]);
  const refusing = (args) => (args[0] === "describe-secret" ? ok("0") : failed("example refusal"));
  await assert.rejects(make(refusing), /could not store the key: example refusal/);
});

test("each further key goes in beside what is there, on stdin, and is never shown; the copies' public half is", async () => {
  for (const [which, { name }] of Object.entries(ADDED)) {
    const held = { ...JSON.parse(await newValue()), OTHER: "example" };
    const calls = [];
    const run = (args, input) => (calls.push([args, input]), args[0] === "get-secret-value" ? ok(`${JSON.stringify(held)}\n`) : ok());
    const said = await add(which, run, NOW);
    assert.deepEqual(calls.map(([args]) => args[0]), ["get-secret-value", "put-secret-value"]);
    for (const [args] of calls) assert.ok(args.includes(CONTAINER));
    const [args, input] = calls[1];
    const { [name]: key, ...rest } = JSON.parse(input);
    assert.deepEqual(rest, held);
    assert.match(key, /^family-stage-\d{4}-\d{2}-\d{2}:[0-9a-f]{64}$/);
    assert.match(args[args.indexOf("--client-request-token") + 1], /^[a-z-]{32,64}$/);
    const shown = JSON.stringify([calls[0], args, said]);
    for (const secret of [key.split(":")[1], JSON.parse(held.AWS_FEDERATION_SIGNING_KEYS)[0].jwk.d]) assert.equal(shown.includes(secret), false);
    assert.equal(said.includes(publicHalf(key)), which === "copies");
  }
  assert.notEqual(newSeedKey(), newSeedKey());
  // Secrets Manager refuses a second value under one token: each key has its own
  assert.equal(new Set(Object.values(ADDED).map((a) => a.token)).size, 2);
});

test("the public half is the one that checks what the key signs", async () => {
  const key = newSeedKey();
  const [, seed] = key.split(":");
  const [kid, half] = publicHalf(key).split(":");
  assert.equal(kid, key.split(":")[0]);
  const der = Buffer.from(`302e020100300506032b657004220420${seed}`, "hex");
  const sign = await webcrypto.subtle.importKey("pkcs8", der, "Ed25519", false, ["sign"]);
  const check = await webcrypto.subtle.importKey("raw", Buffer.from(half, "hex"), "Ed25519", false, ["verify"]);
  const text = Buffer.from("example");
  assert.ok(await webcrypto.subtle.verify("Ed25519", check, await webcrypto.subtle.sign("Ed25519", sign, text), text));
});

test("no key is made twice, nor where the federation key is not, and no refusal shows a value", async () => {
  const secret = "example-private-part";
  for (const which of Object.keys(ADDED)) {
    const there = newSeedKey();
    for (const [answer, outcome] of [
      [ok(JSON.stringify({ AWS_FEDERATION_SIGNING_KEYS: secret, [ADDED[which].name]: there })), /already has/],
      [ok(JSON.stringify({ OTHER: secret })), /does not hold the federation key/],
      [ok(`not json ${secret}`), /does not hold the federation key/],
      [ok("null"), /does not hold the federation key/],
      [failed("AccessDeniedException"), /could not read .*AccessDenied/],
    ]) {
      const calls = [];
      const said = await add(which, (args) => (calls.push(args[0]), answer), NOW).catch((e) => e.message);
      assert.match(said, outcome);
      for (const s of [secret, there.split(":")[1]]) assert.equal(said.includes(s), false);
      assert.deepEqual(calls, ["get-secret-value"]);
    }
    const refusing = (args) => (args[0] === "get-secret-value" ? ok(JSON.stringify({ AWS_FEDERATION_SIGNING_KEYS: secret })) : failed("example refusal"));
    await assert.rejects(add(which, refusing, NOW), /could not store the key: example refusal/);
  }
});

test("no further key is made before the deployed service knows it, or while a deploy runs", async () => {
  for (const [which, { name }] of Object.entries(ADDED)) {
    const known = `const ${name} = "${name}";`;
    const asking = (check, runs) => (args) => (args[0].includes("/contents/") ? check : runs);
    assert.equal(tooEarly(name, asking(ok(`a\n${known}\nb`), ok("0\n"))), null);
    for (const [check, runs, why] of [
      [ok(`const SECRETS = ["AWS_FEDERATION_SIGNING_KEYS"];\n// ${known}\n`), ok("0"), new RegExp(`does not know ${name} yet`)],
      [failed("example 404"), ok("0"), /could not read .*example 404/],
      [ok(known), ok("1\n"), /run is going on/],
      [ok(known), ok(""), /run is going on/],
      [ok(known), failed("example 403"), /could not see .*example 403/],
    ]) {
      assert.match(tooEarly(name, asking(check, runs)), why);
      const calls = [];
      await assert.rejects(add(which, (args) => calls.push(args), (n) => tooEarly(n, asking(check, runs))), /nothing was made/);
      assert.deepEqual(calls, []);
    }
    // it asks for what was deployed last, not for main
    const asked = [];
    tooEarly(name, (args) => (asked.push(args[0]), ok(known)));
    assert.match(asked[0], /deploy-check\.mjs\?ref=release\/deploy-family-identity$/);
  }
});

test("an argument it does not know makes nothing", () => {
  const script = fileURLToPath(new URL("./family-identity-stage-key.mjs", import.meta.url));
  for (const args of [["app"], ["toString"], ["app-token", "more"], ["copies", "app-token"]]) {
    const r = spawnSync(process.execPath, [script, ...args], { encoding: "utf8", env: { ...process.env, PATH: "/nonexistent" } });
    assert.equal(r.status, 1);
    assert.match(r.stderr, /^usage:/);
  }
});

test("run as it is on the jumpbox, the CLI can open its stdin and gets the whole value", (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "family-identity-key-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  // opens /dev/stdin by name, as the AWS CLI does for file:///dev/stdin
  const stub = `#!/bin/sh
printf '%s\\n' "$*" >> "${dir}/args"
case "$2" in
  describe-secret) echo 0 ;;
  put-secret-value) python3 -c 'import sys; sys.stdout.write(open("/dev/stdin").read())' > "${dir}/value" ;;
esac
`;
  fs.writeFileSync(path.join(dir, "aws"), stub, { mode: 0o755 });
  const script = fileURLToPath(new URL("./family-identity-stage-key.mjs", import.meta.url));
  const r = spawnSync(process.execPath, [script], {
    encoding: "utf8",
    env: { ...process.env, PATH: `${dir}:${process.env.PATH}` },
  });
  assert.equal(r.status, 0, r.stderr);
  const value = fs.readFileSync(path.join(dir, "value"), "utf8");
  const { d } = JSON.parse(JSON.parse(value).AWS_FEDERATION_SIGNING_KEYS)[0].jwk;
  assert.ok(d.length > 40);
  assert.equal((r.stdout + r.stderr + fs.readFileSync(path.join(dir, "args"), "utf8")).includes(d), false);
});
