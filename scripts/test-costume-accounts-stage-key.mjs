// scripts/costume-accounts-stage-key.mjs against a stand-in for the AWS CLI: two keys of Costume's own, made once, in the service's
// formats, never on a command line or in what it says.
import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";
import test from "node:test";
import { AGENTS, CONTAINER, google, make, newValue, owner, review, signIn, testers } from "./costume-accounts-stage-key.mjs";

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

const versioned = (value, version = "v1") => ok(JSON.stringify([version, JSON.stringify(value)]));

test("Google's secret goes in on stdin beside the two keys, in place of the one before, and is never shown", async () => {
  const secret = `GOCSPX-${"x".repeat(28)}`;
  const keys = JSON.parse(await newValue());
  for (const before of [keys, { ...keys, GOOGLE_CLIENT_SECRET: `GOCSPX-${"o".repeat(28)}` }]) {
    const calls = [];
    const said = google(`${secret}\n`, (args, input) => {
      calls.push([args, input]);
      if (args[0] === "get-secret-value") return versioned(before, "v1");
      if (args[0] === "put-secret-value") return ok("v2\n");
      return ok("");
    });
    assert.deepEqual(calls.map(([args]) => args[0]), ["get-secret-value", "put-secret-value", "update-secret-version-stage"]);
    for (const [args] of calls) assert.ok(args.includes(CONTAINER));
    assert.equal(calls[1][0][calls[1][0].indexOf("--version-stages") + 1], "COSTUME_ACCOUNTS_NEXT");
    assert.deepEqual(JSON.parse(calls[1][1]), { ...keys, GOOGLE_CLIENT_SECRET: secret });
    assert.equal(calls[2][0][calls[2][0].indexOf("--move-to-version-id") + 1], "v2");
    assert.equal(calls[2][0][calls[2][0].indexOf("--remove-from-version-id") + 1], "v1");
    assert.equal(JSON.stringify([calls[0], calls[1][0], calls[2][0], said]).includes(secret), false);
  }
});

test("what is no such secret, or has no keys to stand beside, stores nothing", () => {
  const good = `GOCSPX-${"x".repeat(28)}`;
  for (const bad of ["", "1-x.apps.googleusercontent.com", `${good} ${good}`]) assert.throws(() => google(bad, () => assert.fail("nothing is asked")), /not the secret of a Google web client/);
  for (const held of [failed("AccessDeniedException"), versioned({}), ok('["", "{}"]'), ok("private-part")]) {
    const calls = [];
    assert.throws(() => google(good, (args) => (calls.push(args[0]), held)), (e) => /could not read|make them first/.test(e.message) && !e.message.includes("private-part"));
    assert.deepEqual(calls, ["get-secret-value"]);
  }
  const both = { AWS_FEDERATION_SIGNING_KEYS: "[]", APP_TOKEN_KEY: "k" };
  assert.throws(() => google(good, (args) => (args[0] === "get-secret-value" ? versioned(both) : failed("example refusal"))), /could not store the secret: example refusal/);
});

test("the sign-in's two secrets go in on stdin beside what is there, once, and are never shown", async () => {
  const keys = { ...JSON.parse(await newValue()), GOOGLE_CLIENT_SECRET: `GOCSPX-${"x".repeat(28)}` };
  const calls = [];
  const said = await signIn((args, input) => {
    calls.push([args, input]);
    if (args[0] === "get-secret-value") return versioned(keys, "v1");
    if (args[0] === "put-secret-value") return ok("v2\n");
    return ok("");
  });
  assert.deepEqual(calls.map(([args]) => args[0]), ["get-secret-value", "put-secret-value", "update-secret-version-stage"]);
  const [args, input] = calls[1];
  assert.equal(args[args.indexOf("--version-stages") + 1], "COSTUME_ACCOUNTS_NEXT");
  assert.equal(args.includes("--client-request-token"), false);
  assert.equal(calls[2][0][calls[2][0].indexOf("--move-to-version-id") + 1], "v2");
  assert.equal(calls[2][0][calls[2][0].indexOf("--remove-from-version-id") + 1], "v1");
  const { OIDC_SIGNING_KEYS, OIDC_SECRET, ...rest } = JSON.parse(input);
  assert.deepEqual(rest, keys);
  const [{ kid, jwk }, ...more] = JSON.parse(OIDC_SIGNING_KEYS);
  assert.deepEqual([more, jwk.crv], [[], "P-256"]);
  assert.match(kid, /^costume-stage-sign-in-\d{4}-\d{2}-\d{2}$/);
  assert.notEqual(jwk.d, JSON.parse(keys.AWS_FEDERATION_SIGNING_KEYS)[0].jwk.d);
  assert.match(OIDC_SECRET, /^[0-9a-f]{64}$/);
  const shown = JSON.stringify([calls[0], args, calls[2][0], said]);
  for (const secret of [jwk.d, OIDC_SECRET]) assert.equal(shown.includes(secret), false);

  // never in place of the ones there are
  const both = { ...keys, OIDC_SIGNING_KEYS, OIDC_SECRET };
  for (const [held, says] of [
    [both, /already holds/],
    [{ ...keys, OIDC_SECRET }, /not the other/],
    [{}, /make them first/],
  ]) {
    const asked = [];
    const out = await signIn((a) => (asked.push(a[0]), versioned(held))).catch((e) => e.message);
    assert.match(out, says);
    assert.deepEqual(asked, ["get-secret-value"]);
  }
  await assert.rejects(signIn((a) => (a[0] === "get-secret-value" ? versioned(keys) : failed("example refusal"))), /could not store the sign-in's secrets: example refusal/);
});

test("one shown address is drawn once beside the rest, our agents get it, and nothing shows it", async () => {
  const keys = { ...JSON.parse(await newValue()), OIDC_SIGNING_KEYS: "[]", OIDC_SECRET: "cc".repeat(32) };
  const run = (value, told = ok("name\n")) => {
    const calls = [];
    const go = () =>
      review((args, input) => {
        calls.push([args, input]);
        if (args[0] === "get-secret-value") return versioned(value, "v1");
        if (args[0] === "put-secret-value") return args.includes(AGENTS) ? told : ok("v2\n");
        return ok("");
      });
    return { calls, go };
  };
  const first = run(keys);
  const said = first.go();
  assert.deepEqual(first.calls.map(([args]) => args[0]), ["get-secret-value", "put-secret-value", "update-secret-version-stage", "put-secret-value"]);
  const { REVIEW_ADDRESS, ...rest } = JSON.parse(first.calls[1][1]);
  assert.deepEqual(rest, keys);
  assert.match(REVIEW_ADDRESS, /^success\+[a-z0-9]{32}@simulator\.amazonses\.com$/);
  assert.match(first.calls[2][0].join(" "), /--version-stage AWSCURRENT --move-to-version-id v2 --remove-from-version-id v1$/);
  assert.ok(first.calls[3][0].includes(AGENTS));
  assert.deepEqual(JSON.parse(first.calls[3][1]), { address: REVIEW_ADDRESS });
  assert.equal(JSON.stringify([first.calls.map(([args]) => args), said]).includes(REVIEW_ADDRESS), false);
  // asked again, it draws none, and gives them the one that is there
  const again = run({ ...keys, REVIEW_ADDRESS });
  assert.match(again.go(), /was there already/);
  assert.deepEqual(again.calls.map(([args]) => args[0]), ["get-secret-value", "put-secret-value"]);
  assert.deepEqual(JSON.parse(again.calls[1][1]), { address: REVIEW_ADDRESS });
  // one that somebody typed is nobody's to show, and a half that failed is said
  const typed = run({ ...keys, REVIEW_ADDRESS: "somebody@example.com" });
  assert.throws(typed.go, (e) => /wasn't made here; nothing was stored/.test(e.message) && !e.message.includes("somebody"));
  assert.equal(typed.calls.length, 1);
  assert.throws(run({ ...keys, REVIEW_ADDRESS: [REVIEW_ADDRESS] }).go, /wasn't made here; nothing was stored/);
  assert.throws(run(keys, failed("example refusal")).go, /may not\. Run this again: example refusal/);
});

const relay = (who) => `${who}@${"privaterelay.appleid.com"}`;

test("the test people's addresses go in on stdin beside the rest, in place of the list before, and are never shown", async () => {
  const made = { ...JSON.parse(await newValue()), OIDC_SECRET: "cc".repeat(32) };
  for (const before of [made, { ...made, TEST_ADDRESSES: relay("before") }]) {
    const calls = [];
    const said = testers(` ${relay("tester1")}\n${relay("tester2")}\n`, (args, input) => {
      calls.push([args, input]);
      return args[0] === "get-secret-value" ? versioned(before, "v1") : ok("v2\n");
    });
    assert.deepEqual(calls.map(([args]) => args[0]), ["get-secret-value", "put-secret-value", "update-secret-version-stage"]);
    assert.deepEqual(JSON.parse(calls[1][1]), { ...made, TEST_ADDRESSES: `${relay("tester1")} ${relay("tester2")}` });
    assert.match(calls[2][0].join(" "), /--version-stage AWSCURRENT --move-to-version-id v2 --remove-from-version-id v1$/);
    assert.equal(JSON.stringify([calls.map(([args]) => args), said]).includes("tester1"), false);
  }
  const many = Array.from({ length: 13 }, (_, i) => relay(`tester${i}`)).join(" ");
  for (const bad of ["", "tester@example.com", `${relay("a")},${relay("b")}`, `${relay("a")} ${relay("a")}`, many])
    assert.throws(() => testers(bad, () => assert.fail("nothing is asked")), /not one to twelve different relay addresses/);
});

test("the owner's address is read from people/addresses, goes in on stdin beside the rest and is never shown", async () => {
  const made = { ...JSON.parse(await newValue()), TEST_ADDRESSES: relay("tester1") };
  const go = (people) => {
    const calls = [];
    const said = () => owner((args, input) => {
      calls.push([args, input]);
      if (args[0] !== "get-secret-value") return ok("v2\n");
      return args.includes("people/addresses") ? ok(people) : versioned(made, "v1");
    });
    return { said, calls };
  };
  const { said, calls } = go(JSON.stringify({ owner: "Pat.Owner@example.com", family: ["other@example.com"] }));
  const what = said();
  assert.deepEqual(calls.map(([args]) => args[0]), ["get-secret-value", "get-secret-value", "put-secret-value", "update-secret-version-stage"]);
  assert.deepEqual(JSON.parse(calls[2][1]), { ...made, PERSON_ADDRESS: "pat.owner@example.com" });
  assert.equal(JSON.stringify([calls.map(([args]) => args), what]).toLowerCase().includes("pat.owner"), false);
  for (const bad of ["", "{}", '{"owner": ["pat@example.com"]}', '{"owner": "pat"}', '{"owner": "*@example.com"}', '{"owner": "pat@example.com, other@example.com"}']) {
    const refused = go(bad);
    assert.throws(refused.said, (e) => /no address of the owner's; nothing was stored/.test(e.message) && !e.message.includes("pat"));
    assert.equal(refused.calls.length, 1);
  }
});

test("overlapping sign-in and google writes refuse the stale writer instead of clobbering, and retry cleanly", async () => {
  const base = { ...JSON.parse(await newValue()), GOOGLE_CLIENT_SECRET: `GOCSPX-${"o".repeat(28)}` };
  const freshGoogle = `GOCSPX-${"n".repeat(28)}`;

  // In-memory Secrets Manager stub enforcing compare-and-swap on AWSCURRENT
  const makeStore = (initial) => {
    let seq = 1;
    let current = "v1";
    const versions = new Map([["v1", JSON.stringify(initial)]]);
    return {
      currentValue: () => JSON.parse(versions.get(current)),
      run(args, input) {
        if (args[0] === "get-secret-value") return ok(JSON.stringify([current, versions.get(current)]));
        if (args[0] === "put-secret-value") {
          const id = `v${++seq}`;
          versions.set(id, input);
          return ok(`${id}\n`);
        }
        if (args[0] === "update-secret-version-stage") {
          const from = args[args.indexOf("--remove-from-version-id") + 1];
          const to = args[args.indexOf("--move-to-version-id") + 1];
          if (from !== current) return failed("InvalidParameterException: Version stage AWSCURRENT is not on " + from);
          current = to;
          return ok("");
        }
        return failed("unexpected call: " + args[0]);
      },
    };
  };

  // Race 1: signIn reads v1; google updates v1 -> v2 before signIn moves AWSCURRENT
  const store1 = makeStore(base);
  await assert.rejects(
    signIn((args, input) => {
      if (args[0] === "put-secret-value") {
        // Interleave google write while signIn is between read and stage-move
        google(freshGoogle, (a, i) => store1.run(a, i));
      }
      return store1.run(args, input);
    }),
    /was changed by somebody else meanwhile/,
  );
  // Google's new secret survived intact, and a retry of signIn succeeds and keeps it
  assert.equal(store1.currentValue().GOOGLE_CLIENT_SECRET, freshGoogle);
  assert.equal(Object.hasOwn(store1.currentValue(), "OIDC_SECRET"), false);
  await signIn((a, i) => store1.run(a, i));
  assert.equal(store1.currentValue().GOOGLE_CLIENT_SECRET, freshGoogle);
  assert.equal(typeof store1.currentValue().OIDC_SECRET, "string");
  assert.equal(typeof store1.currentValue().OIDC_SIGNING_KEYS, "string");

  // Race 2: google reads v1; signIn updates v1 -> v2 before google moves AWSCURRENT
  const store2 = makeStore(base);
  let raceSignInDone;
  assert.throws(
    () =>
      google(freshGoogle, (args, input) => {
        if (args[0] === "update-secret-version-stage") {
          // Simulate signIn already having moved AWSCURRENT to v2
          const staged = store2.run(["put-secret-value"], JSON.stringify({ ...base, OIDC_SIGNING_KEYS: "[]", OIDC_SECRET: "cc".repeat(32) })).stdout.trim();
          store2.run(["update-secret-version-stage", "--move-to-version-id", staged, "--remove-from-version-id", "v1"]);
          raceSignInDone = staged;
        }
        return store2.run(args, input);
      }),
    /was changed by somebody else meanwhile/,
  );
  assert.ok(raceSignInDone);
  assert.equal(store2.currentValue().OIDC_SECRET, "cc".repeat(32));
  google(freshGoogle, (a, i) => store2.run(a, i));
  assert.equal(store2.currentValue().GOOGLE_CLIENT_SECRET, freshGoogle);
  assert.equal(store2.currentValue().OIDC_SECRET, "cc".repeat(32));
});
