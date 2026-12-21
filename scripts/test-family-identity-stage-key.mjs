// scripts/family-identity-stage-key.mjs against a stand-in for the AWS CLI: one key, made once, in the service's format,
// never on a command line or in what it says.
import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";
import test from "node:test";
import { CONTAINER, make, newValue } from "./family-identity-stage-key.mjs";

const ok = (stdout = "") => ({ status: 0, stdout, stderr: "" });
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
