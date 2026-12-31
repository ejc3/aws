// scripts/costume-accounts-stage-key.mjs against a stand-in for the AWS CLI: two keys of Costume's own, made once, in the service's
// formats, never on a command line or in what it says.
import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";
import test from "node:test";
import { CONTAINER, google, make, newValue, signIn } from "./costume-accounts-stage-key.mjs";

const ok = (stdout = "") => ({ status: 0, stdout, stderr: "" });
const failed = (stderr) => ({ status: 254, stdout: "", stderr });

test("the value is a P-256 key that signs and an app-token key, both named Costume's", async () => {
  const value = JSON.parse(await newValue());
  assert.deepEqual(Object.keys(value), ["AWS_FEDERATION_SIGNING_KEYS", "APP_TOKEN_KEY"]);
  const [{ kid, jwk }, ...more] = JSON.parse(value.AWS_FEDERATION_SIGNING_KEYS);
  assert.deepEqual(more, []);
  assert.match(kid, /^costume-stage-\d{4}-\d{2}-\d{2}$/);
  assert.match(value.APP_TOKEN_KEY, /^costume-stage-\d{4}-\d{2}-\d{2}:[0-9a-f]{64}$/);
  const alg = { name: "ECDSA", namedCurve: "P-256" };
  const how = { name: "ECDSA", hash: "SHA-256" };
  const { d: _private, ...pub } = jwk;
  const text = new TextEncoder().encode("example");
  const signed = await webcrypto.subtle.sign(how, await webcrypto.subtle.importKey("jwk", jwk, alg, false, ["sign"]), text);
  assert.ok(await webcrypto.subtle.verify(how, await webcrypto.subtle.importKey("jwk", pub, alg, false, ["verify"]), signed, text));
  assert.notEqual(value.APP_TOKEN_KEY, JSON.parse(await newValue()).APP_TOKEN_KEY);
});

test("an empty container gets both on stdin, and neither the command line nor the message has them", async () => {
  const calls = [];
  const said = await make((args, input) => (calls.push([args, input]), ok("0\n")));
  assert.deepEqual(calls.map(([args]) => args[0]), ["describe-secret", "put-secret-value"]);
  for (const [args] of calls) assert.ok(args.includes(CONTAINER));
  const [args, input] = calls[1];
  assert.ok(args.includes("file:///dev/stdin"));
  // the same token every time: of two runs at once, Secrets Manager refuses the second
  assert.match(args[args.indexOf("--client-request-token") + 1], /^costume-[a-z-]{24,56}$/);
  const value = JSON.parse(input);
  const shown = JSON.stringify([calls[0], args, said]);
  for (const secret of [value.APP_TOKEN_KEY.split(":")[1], JSON.parse(value.AWS_FEDERATION_SIGNING_KEYS)[0].jwk.d]) assert.equal(shown.includes(secret), false);
});

test("a container with a value is left alone, and a failure stores nothing or says so", async () => {
  for (const answer of [ok("1\n"), ok("")]) {
    const calls = [];
    assert.match(await make((args) => (calls.push(args[0]), answer)), /already has a value/);
    assert.deepEqual(calls, ["describe-secret"]);
  }
  await assert.rejects(make(() => failed("AccessDeniedException")), /could not read .*AccessDenied/);
  await assert.rejects(make((args) => (args[0] === "describe-secret" ? ok("0") : failed("example refusal"))), /could not store the keys: example refusal/);
});

test("Google's secret goes in on stdin beside the two keys, in place of the one before, and is never shown", async () => {
  const secret = `GOCSPX-${"x".repeat(28)}`;
  const keys = JSON.parse(await newValue());
  for (const before of [keys, { ...keys, GOOGLE_CLIENT_SECRET: `GOCSPX-${"o".repeat(28)}` }]) {
    const calls = [];
    const said = google(`${secret}\n`, (args, input) => (calls.push([args, input]), ok(args[0] === "get-secret-value" ? JSON.stringify(before) : "")));
    assert.deepEqual(calls.map(([args]) => args[0]), ["get-secret-value", "put-secret-value"]);
    for (const [args] of calls) assert.ok(args.includes(CONTAINER));
    assert.deepEqual(JSON.parse(calls[1][1]), { ...keys, GOOGLE_CLIENT_SECRET: secret });
    assert.equal(JSON.stringify([calls[0], calls[1][0], said]).includes(secret), false);
  }
});

test("what is no such secret, or has no keys to stand beside, stores nothing", () => {
  const good = `GOCSPX-${"x".repeat(28)}`;
  for (const bad of ["", "1-x.apps.googleusercontent.com", `${good} ${good}`]) assert.throws(() => google(bad, () => assert.fail("nothing is asked")), /not the secret of a Google web client/);
  for (const held of [failed("AccessDeniedException"), ok("{}"), ok("private-part")]) {
    const calls = [];
    assert.throws(() => google(good, (args) => (calls.push(args[0]), held)), (e) => /could not read|make them first/.test(e.message) && !e.message.includes("private-part"));
    assert.deepEqual(calls, ["get-secret-value"]);
  }
  const both = JSON.stringify({ AWS_FEDERATION_SIGNING_KEYS: "[]", APP_TOKEN_KEY: "k" });
  assert.throws(() => google(good, (args) => (args[0] === "get-secret-value" ? ok(both) : failed("example refusal"))), /could not store the secret: example refusal/);
});

test("the sign-in's two secrets go in on stdin beside what is there, once, and are never shown", async () => {
  const keys = { ...JSON.parse(await newValue()), GOOGLE_CLIENT_SECRET: `GOCSPX-${"x".repeat(28)}` };
  const calls = [];
  const said = await signIn((args, input) => (calls.push([args, input]), ok(args[0] === "get-secret-value" ? JSON.stringify(keys) : "")));
  assert.deepEqual(calls.map(([args]) => args[0]), ["get-secret-value", "put-secret-value"]);
  const [args, input] = calls[1];
  assert.match(args[args.indexOf("--client-request-token") + 1], /^costume-[a-z-]{24,56}$/);
  const { OIDC_SIGNING_KEYS, OIDC_SECRET, ...rest } = JSON.parse(input);
  assert.deepEqual(rest, keys);
  const [{ kid, jwk }, ...more] = JSON.parse(OIDC_SIGNING_KEYS);
  assert.deepEqual([more, jwk.crv], [[], "P-256"]);
  assert.match(kid, /^costume-stage-sign-in-\d{4}-\d{2}-\d{2}$/);
  assert.notEqual(jwk.d, JSON.parse(keys.AWS_FEDERATION_SIGNING_KEYS)[0].jwk.d);
  assert.match(OIDC_SECRET, /^[0-9a-f]{64}$/);
  const shown = JSON.stringify([calls[0], args, said]);
  for (const secret of [jwk.d, OIDC_SECRET]) assert.equal(shown.includes(secret), false);

  // never in place of the ones there are
  const both = { ...keys, OIDC_SIGNING_KEYS, OIDC_SECRET };
  for (const [held, says] of [
    [both, /already holds/],
    [{ ...keys, OIDC_SECRET }, /not the other/],
    [{}, /make them first/],
  ]) {
    const asked = [];
    const out = await signIn((a) => (asked.push(a[0]), ok(JSON.stringify(held)))).catch((e) => e.message);
    assert.match(out, says);
    assert.deepEqual(asked, ["get-secret-value"]);
  }
  await assert.rejects(signIn((a) => (a[0] === "get-secret-value" ? ok(JSON.stringify(keys)) : failed("example refusal"))), /could not store the sign-in's secrets: example refusal/);
});
