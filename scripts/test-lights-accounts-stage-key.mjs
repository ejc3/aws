// scripts/lights-accounts-stage-key.mjs against a stand-in for the AWS CLI: two keys and two made-up people of Lights' own, made once in the
// Dolphin account, in the service's formats, never on a command line or in what it says; and the test people's list beside them.
import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";
import test from "node:test";
import { CONTAINER, inDolphin, make, newValue, testers } from "./lights-accounts-stage-key.mjs";

const ok = (stdout = "") => ({ status: 0, stdout, stderr: "" });
const failed = (stderr) => ({ status: 254, stdout: "", stderr });
const relay = (name) => `${name}@${["privaterelay", "appleid", "com"].join(".")}`;

test("the value is a P-256 key that signs, an app-token key and two people, all named Lights'", async () => {
  const value = JSON.parse(await newValue());
  assert.deepEqual(Object.keys(value), ["AWS_FEDERATION_SIGNING_KEYS", "APP_TOKEN_KEY", "CHECK_ACCOUNTS"]);
  const [{ kid, jwk }, ...more] = JSON.parse(value.AWS_FEDERATION_SIGNING_KEYS);
  assert.deepEqual(more, []);
  assert.match(kid, /^lights-stage-\d{4}-\d{2}-\d{2}$/);
  assert.match(value.APP_TOKEN_KEY, /^lights-stage-\d{4}-\d{2}-\d{2}:[0-9a-f]{64}$/);
  assert.match(value.CHECK_ACCOUNTS, /^lights-stage-one-[a-z0-9]{32}@family-smoke\.invalid [2-9A-HJKMNP-TV-Z]{16}\nlights-stage-other-[a-z0-9]{32}@family-smoke\.invalid [2-9A-HJKMNP-TV-Z]{16}$/);
  const alg = { name: "ECDSA", namedCurve: "P-256" };
  const how = { name: "ECDSA", hash: "SHA-256" };
  const { d: _private, ...pub } = jwk;
  const text = new TextEncoder().encode("example");
  const signed = await webcrypto.subtle.sign(how, await webcrypto.subtle.importKey("jwk", jwk, alg, false, ["sign"]), text);
  assert.ok(await webcrypto.subtle.verify(how, await webcrypto.subtle.importKey("jwk", pub, alg, false, ["verify"]), signed, text));
  const again = JSON.parse(await newValue());
  for (const name of Object.keys(value)) assert.notEqual(value[name], again[name]);
});

test("the CLI runs with a whole session of the Dolphin account and no profile, or not at all", () => {
  const session = { AccessKeyId: "example-id", SecretAccessKey: "example-secret", SessionToken: "example-token" };
  const asked = [];
  const used = [];
  const aws = inDolphin((...a) => (asked.push(a), ok(JSON.stringify({ Credentials: session }))), (...a) => (used.push(a), ok()));
  aws(["describe-secret"], "value");
  assert.equal(asked.length, 1);
  assert.match(asked[0][1].join(" "), /^sts assume-role --role-arn arn:aws:iam::\d{12}:role\/OrganizationAccountAccessRole /);
  assert.deepEqual(used, [[["describe-secret"], "value", {
    AWS_ACCESS_KEY_ID: "example-id", AWS_SECRET_ACCESS_KEY: "example-secret", AWS_SESSION_TOKEN: "example-token", AWS_PROFILE: undefined, AWS_DEFAULT_PROFILE: undefined,
  }]]);
  const never = () => assert.fail("nothing runs with the caller's own credentials");
  assert.throws(() => inDolphin(() => failed("AccessDenied"), never), /no session in the Dolphin account: AccessDenied/);
  for (const answer of ["example-secret", "{}", JSON.stringify({ Credentials: { ...session, SessionToken: "" } })])
    assert.throws(() => inDolphin(() => ok(answer), never), (e) => /could not be read/.test(e.message) && !e.message.includes("example-secret"));
});

test("an empty container gets all of it on stdin, and neither the command line nor the message has any", async () => {
  const calls = [];
  const said = await make((args, input) => (calls.push([args, input]), ok("0\n")));
  assert.deepEqual(calls.map(([args]) => args[0]), ["describe-secret", "put-secret-value"]);
  for (const [args] of calls) assert.ok(args.includes(CONTAINER));
  const [args, input] = calls[1];
  assert.ok(args.includes("file:///dev/stdin"));
  // the same token every time: of two runs at once, Secrets Manager refuses the second
  assert.match(args[args.indexOf("--client-request-token") + 1], /^lights-[a-z-]{25,57}$/);
  const value = JSON.parse(input);
  const shown = JSON.stringify([calls[0], args, said]);
  const secrets = [value.APP_TOKEN_KEY.split(":")[1], JSON.parse(value.AWS_FEDERATION_SIGNING_KEYS)[0].jwk.d, ...value.CHECK_ACCOUNTS.split(/\s/)];
  for (const secret of secrets) assert.equal(shown.includes(secret), false);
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

test("the test people's addresses go in on stdin beside the rest, in place of the list before, and are never shown", async () => {
  const made = JSON.parse(await newValue());
  for (const before of [made, { ...made, TEST_ADDRESSES: relay("before") }]) {
    const calls = [];
    const answers = { "get-secret-value": ok(JSON.stringify(["version-read", JSON.stringify(before)])), "put-secret-value": ok("version-new\n") };
    const said = testers(` ${relay("tester1")}\n${relay("tester2")}\n`, (args, input) => (calls.push([args, input]), answers[args[0]] ?? ok()));
    assert.deepEqual(calls.map(([args]) => args[0]), ["get-secret-value", "put-secret-value", "update-secret-version-stage"]);
    for (const [args] of calls) assert.ok(args.includes(CONTAINER));
    assert.deepEqual(JSON.parse(calls[1][1]), { ...made, TEST_ADDRESSES: `${relay("tester1")} ${relay("tester2")}` });
    // not the current value until the one that was read is still that
    assert.equal(calls[1][0][calls[1][0].indexOf("--version-stages") + 1], "LIGHTS_ACCOUNTS_NEXT");
    assert.match(calls[2][0].join(" "), /--version-stage AWSCURRENT --move-to-version-id version-new --remove-from-version-id version-read$/);
    assert.equal(JSON.stringify([calls[0], calls[1][0], calls[2], said]).includes("tester1"), false);
  }
});

test("what is no such list, or has no keys to stand beside, stores nothing; and a container changed meanwhile keeps that change", () => {
  const many = Array.from({ length: 13 }, (_, i) => relay(`tester${i}`)).join(" ");
  for (const bad of ["", "tester@example.com", `${relay("a")},${relay("b")}`, `${relay("a")} ${relay("a")}`, many])
    assert.throws(() => testers(bad, () => assert.fail("nothing is asked")), /not one to twelve different relay addresses/);
  for (const held of [
    failed("AccessDeniedException"),
    ok(JSON.stringify(["v", "{}"])),
    ok(JSON.stringify(["", JSON.stringify({ AWS_FEDERATION_SIGNING_KEYS: "[]", APP_TOKEN_KEY: "k" })])),
    ok(JSON.stringify(["v", "private-part"])),
  ]) {
    const calls = [];
    assert.throws(() => testers(relay("a"), (args) => (calls.push(args[0]), held)), (e) => /could not read|make them first/.test(e.message) && !e.message.includes("private-part"));
    assert.deepEqual(calls, ["get-secret-value"]);
  }
  const both = ok(JSON.stringify(["v", JSON.stringify({ AWS_FEDERATION_SIGNING_KEYS: "[]", APP_TOKEN_KEY: "k" })]));
  const refusing = (which) => (args) => (args[0] === which ? failed("example refusal") : args[0] === "get-secret-value" ? both : ok("new"));
  assert.throws(() => testers(relay("a"), refusing("put-secret-value")), /could not store the addresses: example refusal/);
  assert.throws(() => testers(relay("a"), (args) => (args[0] === "get-secret-value" ? both : ok("  \n"))), /returned no version id/);
  assert.throws(() => testers(relay("a"), refusing("update-secret-version-stage")), /not in use, .*Run this again: example refusal/);
});
