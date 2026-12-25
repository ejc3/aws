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
import { ADDED, add, AGENTS, checkAccounts, CONTAINER, load, make, newSeedKey, newValue, publicHalf, shownAddresses, testAddresses, TESTS, tooEarly } from "./family-identity-stage-key.mjs";

const ok = (stdout = "") => ({ status: 0, stdout, stderr: "" });
const NOW = () => null;
/** What the CLI prints of a value: its version and itself. */
const current = (value, version = "example-version-1") => ok(`${JSON.stringify([version, value])}\n`);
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

/** The keys it signs with, and not the checks' accounts, the shown addresses and the website's key, which have tests of their own below. */
const KEYS = Object.entries(ADDED).filter(([, { anew, first }]) => !anew && !first);

test("each further key goes in beside what is there, on stdin, and is never shown; the copies' public half is", async () => {
  assert.deepEqual(KEYS.map(([which]) => which), ["app-token", "copies"]);
  for (const [which, { name }] of KEYS) {
    const held = { ...JSON.parse(await newValue()), OTHER: "example" };
    const calls = [];
    const answers = { "get-secret-value": current(JSON.stringify(held)), "put-secret-value": ok("example-version-2\n") };
    const run = (args, input) => (calls.push([args, input]), answers[args[0]] ?? ok());
    const said = await add(which, run, NOW);
    assert.deepEqual(calls.map(([args]) => args[0]), ["get-secret-value", "put-secret-value", "update-secret-version-stage"]);
    for (const [args] of calls) assert.ok(args.includes(CONTAINER));
    const [args, input] = calls[1];
    const { [name]: key, ...rest } = JSON.parse(input);
    assert.deepEqual(rest, held);
    assert.match(key, /^family-stage-\d{4}-\d{2}-\d{2}:[0-9a-f]{64}$/);
    // not the current value until the next call, which names the one that was read
    assert.equal(args[args.indexOf("--version-stages") + 1], "FAMILY_IDENTITY_NEXT");
    assert.deepEqual(calls[2][0].slice(-6), [
      ...["--version-stage", "AWSCURRENT"],
      ...["--move-to-version-id", "example-version-2", "--remove-from-version-id", "example-version-1"],
    ]);
    const shown = JSON.stringify([calls[0], args, calls[2], said]);
    for (const secret of [key.split(":")[1], JSON.parse(held.AWS_FEDERATION_SIGNING_KEYS)[0].jwk.d]) assert.equal(shown.includes(secret), false);
    assert.equal(said.includes(publicHalf(key)), which === "copies");
  }
  assert.notEqual(newSeedKey(), newSeedKey());
});

test("of two runs at once the later is refused, and no key is lost", async () => {
  // Secrets Manager as far as these calls go
  const versions = { v1: JSON.stringify({ AWS_FEDERATION_SIGNING_KEYS: "example" }) };
  let at = "v1";
  let made = 1;
  const store = (args, input) => {
    const value = (name) => args[args.indexOf(name) + 1];
    if (args[0] === "get-secret-value") return current(versions[at], at);
    if (args[0] === "put-secret-value") {
      versions[`v${++made}`] = input;
      return ok(`v${made}\n`);
    }
    if (value("--remove-from-version-id") !== at) return failed("example: that version is not the current one");
    at = value("--move-to-version-id");
    return ok();
  };
  for (const [first, second] of [["app-token", "copies"], ["copies", "app-token"], ["copies", "copies"]]) {
    at = "v1";
    // the second runs from start to end between the first one's reading and its writing
    let other;
    const interrupted = (args, input) => {
      if (args[0] === "put-secret-value") other ??= add(second, store, NOW);
      return store(args, input);
    };
    await assert.rejects(add(first, interrupted, NOW), /not in use.*Run this again/);
    assert.match(await other, /is stored/);
    const kept = JSON.parse(versions[at])[ADDED[second].name];
    assert.ok(kept);
    // asked again, the first has its turn, and the other's key is still the same
    assert.match(await add(first, store, NOW), first === second ? /already has/ : /is stored/);
    const now = JSON.parse(versions[at]);
    assert.equal(now[ADDED[second].name], kept);
    assert.ok(now[ADDED[first].name] && now.AWS_FEDERATION_SIGNING_KEYS);
  }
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
      // the drawn addresses are looked at first: below
      ...(ADDED[which].right ? [] : [[current(JSON.stringify({ AWS_FEDERATION_SIGNING_KEYS: secret, [ADDED[which].name]: there })), /already has/]]),
      [current(JSON.stringify({ OTHER: secret })), /does not hold the federation key/],
      [current(`not json ${secret}`), /does not hold the federation key/],
      [current("null"), /does not hold the federation key/],
      [failed("AccessDeniedException"), /could not read .*AccessDenied/],
    ]) {
      const calls = [];
      const said = await add(which, (args) => (calls.push(args[0]), answer), NOW).catch((e) => e.message);
      assert.match(said, outcome);
      for (const s of [secret, there.split(":")[1]]) assert.equal(said.includes(s), false);
      assert.deepEqual(calls, ["get-secret-value"]);
    }
    if (which === "review") continue; // it reads people/addresses first: a test of its own, below
    const refusing = (args) => (args[0] === "get-secret-value" ? current(JSON.stringify({ AWS_FEDERATION_SIGNING_KEYS: secret })) : failed("example refusal"));
    await assert.rejects(add(which, refusing, NOW), /could not store the key: example refusal/);
  }
});

test("no further key is made before the deployed service knows it, or while a deploy runs", async () => {
  for (const [which, { name }] of Object.entries(ADDED)) {
    const known = KEYS.some(([key]) => key === which) ? `const ${name} = "${name}";` : `    mayHold: ["EXAMPLE", "${name}"],`;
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

// What dolphin-labs services/identity/src/stage-codes.ts and codes.ts take.
const ACCOUNT = /^(parent|other)-([a-z0-9]{32})@family-smoke\.invalid ([23456789ABCDEFGHJKMNPQRSTVWXYZ]{16})$/;
const FEDERATION = { AWS_FEDERATION_SIGNING_KEYS: "example" };
/** The CLI over one container and people/addresses: what it was asked, and what the container was given. */
const over = (held) => {
  const calls = [];
  const run = (args, input) => {
    calls.push([args, input]);
    return { "get-secret-value": current(JSON.stringify(held)), "put-secret-value": ok("example-version-2\n") }[args[0]] ?? ok();
  };
  const stored = () => JSON.parse(calls.find(([args]) => args[0] === "put-secret-value")[1]);
  return { run, calls, stored, shown: () => JSON.stringify(calls.map(([args]) => args)) };
};

test("the key that the website states its visitors with is 32 random bytes in hex, is shown nowhere, and is made once", async () => {
  const made = [];
  for (let i = 0; i < 2; i++) {
    const aws = over(FEDERATION);
    const said = await add("visitors", aws.run, NOW);
    const { VISITOR_KEYS: key, ...rest } = aws.stored();
    assert.deepEqual(rest, FEDERATION);
    assert.match(key, /^[0-9a-f]{64}$/);
    assert.equal((said + aws.shown()).includes(key), false);
    made.push(key);
  }
  assert.notEqual(made[0], made[1]);
  const there = over({ ...FEDERATION, VISITOR_KEYS: made[0] });
  assert.match(await add("visitors", there.run, NOW), /already has the key .* nothing was made$/);
  await assert.rejects(add("visitors", there.run, NOW, true), /is not replaced here/);
  assert.equal(there.calls.some(([args]) => args[0] === "put-secret-value"), false);
});

test("a rehearsal's addresses are ten, each drawn by itself, shown nowhere, and our agents get them only once the Worker has them", async () => {
  const aws = over(FEDERATION);
  const said = await add("tests", aws.run, NOW);
  const { TEST_ADDRESSES: ten, ...rest } = aws.stored();
  assert.deepEqual(rest, FEDERATION);
  const all = ten.split(" ");
  assert.deepEqual([all.length, new Set(all.map((a) => a.slice(6, 38))).size], [10, 10]);
  for (const a of all) {
    assert.match(a, /^check\+[a-z0-9]{32}@family-test\.dolphin-labs\.dev$/);
    assert.equal((said + aws.shown()).includes(a.slice(6, 38)), false);
  }
  assert.equal(aws.calls.some(([args]) => args.includes(TESTS)), false);
  // one that somebody typed, one too few, or one twice are not ours
  for (const bad of [`${all.slice(1).join(" ")} typed@example.com`, all.slice(1).join(" "), [...all.slice(1), all[1]].join(" ")])
    await assert.rejects(add("tests", over({ ...FEDERATION, TEST_ADDRESSES: bad }).run, NOW), /has a TEST_ADDRESSES that wasn't made here/);
  assert.match(await add("tests", over({ ...FEDERATION, TEST_ADDRESSES: ten }).run, NOW), /already has the tests' ten addresses; nothing was made$/);

  const loading = over({ ...FEDERATION, REVIEW_ADDRESS: shownAddresses(), TEST_ADDRESSES: ten });
  const quiet = (args) => ok(args.includes("--paginate") ? "" : "0\n");
  assert.match(load(() => ({ status: 0 }), quiet, Date.now, loading.run), /^loaded/);
  const given = loading.calls.filter(([args]) => args[0] === "put-secret-value").map(([args, input]) => [args[args.indexOf("--secret-id") + 1], JSON.parse(input)]);
  assert.deepEqual(given.map(([to]) => to), [AGENTS, TESTS]);
  assert.deepEqual(given[1][1], { addresses: all });
  assert.equal(loading.shown().includes(all[0].slice(6, 38)), false);
});

test("the checks' accounts are two, random, with no part in common, and shown nowhere", async () => {
  const aws = over(FEDERATION);
  const said = await add("checks", aws.run, NOW);
  const { CHECK_ACCOUNTS, ...rest } = aws.stored();
  assert.deepEqual(rest, FEDERATION);
  const lines = CHECK_ACCOUNTS.split("\n").map((line) => ACCOUNT.exec(line));
  assert.deepEqual(lines.map(([, who]) => who), ["parent", "other"]);
  for (const [, , random, code] of lines) for (const secret of [random, code]) assert.equal((said + aws.shown()).includes(secret), false);
  const all = [...lines, ...checkAccounts().split("\n").map((line) => ACCOUNT.exec(line))].flatMap(([, , random, code]) => [random, code]);
  assert.equal(new Set(all).size, 8);
});

test("new codes keep the two addresses, whose accounts they are, and replace nothing that isn't there or isn't ours", async () => {
  const old = checkAccounts();
  const aws = over({ ...FEDERATION, CHECK_ACCOUNTS: old, OTHER: "example" });
  assert.match(await add("checks", aws.run, NOW, true), /stored anew/);
  const { CHECK_ACCOUNTS: now, ...rest } = aws.stored();
  assert.deepEqual(rest, { ...FEDERATION, OTHER: "example" });
  const [was, is] = [old, now].map((v) => v.split("\n").map((line) => ACCOUNT.exec(line)));
  assert.deepEqual(is.map(([, , address]) => address), was.map(([, , address]) => address));
  for (const i of [0, 1]) assert.notEqual(is[i][3], was[i][3]);
  for (const [held, why] of [
    [FEDERATION, /no value to replace/],
    [{ ...FEDERATION, CHECK_ACCOUNTS: "somebody@example.com EXAMPLE2EXAMPLE2" }, /not two of ours/],
  ]) {
    const none = over(held);
    const said = await add("checks", none.run, NOW, true).catch((e) => e.message);
    assert.match(said, why);
    assert.equal(said.includes("somebody"), false);
    assert.deepEqual(none.calls.map(([args]) => args[0]), ["get-secret-value"]);
  }
  // a key is never replaced here
  await assert.rejects(add("app-token", over({ ...FEDERATION, APP_TOKEN_KEY: newSeedKey() }).run, NOW, true), /is not replaced here/);
});

const SHOWN = /^(check\+([a-z0-9]{32}))@family-test\.dolphin-labs\.dev \1-second@family-test\.dolphin-labs\.dev$/;

test("the two shown addresses are drawn, and are shown nowhere", async () => {
  for (const [again, held] of [[false, FEDERATION], [true, { ...FEDERATION, REVIEW_ADDRESS: "typed@example.com typed+second@example.com" }]]) {
    const aws = over(held);
    const said = await add("review", aws.run, NOW, again);
    const { REVIEW_ADDRESS: now, ...rest } = aws.stored();
    assert.deepEqual(rest, FEDERATION);
    const [, , drawn] = SHOWN.exec(now);
    for (const secret of [drawn, "typed"]) assert.equal((said + aws.shown()).includes(secret), false);
    assert.match(said, /Next: node scripts\/family-identity-stage-key.mjs load$/);
    // our agents get them from `load`, once the Worker has them
    assert.equal(aws.calls.some(([args]) => args.includes(AGENTS)), false);
  }
  assert.equal(new Set(Array.from({ length: 50 }, () => SHOWN.exec(shownAddresses())[2])).size, 50);
});

test("asked again it makes nothing; one that was typed is no such thing", async () => {
  const now = shownAddresses();
  const [first, second] = now.split(" ");
  const same = over({ ...FEDERATION, REVIEW_ADDRESS: now });
  assert.match(await add("review", same.run, NOW), /already has the two shown addresses; nothing was made$/);
  assert.deepEqual(same.calls.map(([args]) => args[0]), ["get-secret-value"]);
  for (const typed of ["typed@example.com typed+second@example.com", first, `${second} ${first}`, `${first} ${shownAddresses().split(" ")[1]}`]) {
    const aws = over({ ...FEDERATION, REVIEW_ADDRESS: typed });
    const why = await add("review", aws.run, NOW).then(assert.fail, (e) => e.message);
    assert.match(why, /has a REVIEW_ADDRESS that wasn't made here: run `review anew`, then `load`; nothing was made/);
    for (const secret of ["typed", first.slice(6, 38)]) assert.equal(why.includes(secret), false);
    assert.deepEqual(aws.calls.map(([args]) => args[0]), ["get-secret-value"]);
  }
});

test("a load gives our agents the shown addresses once the Worker has them, and says so if it can't", () => {
  const now = shownAddresses();
  const [first, second] = now.split(" ");
  const value = (v, version) => current(typeof v === "string" ? v : JSON.stringify(v), version);
  /** `reads`: what the container says, one time after the other. */
  const asked = (reads, put = ok()) => {
    const calls = [];
    const left = [...reads];
    return { calls, secrets: (args, input) => (calls.push([args, input]), args[0] === "get-secret-value" ? left.shift() : put) };
  };
  const both = value({ ...FEDERATION, REVIEW_ADDRESS: now });
  const good = asked([both, both]);
  const h = hub();
  assert.match(load(() => (assert.equal(good.calls.length, 1), h.run(0)()), h.ask, Date.now, good.secrets), /^loaded/);
  assert.equal(good.calls.length, 3);
  const [args, input] = good.calls[2];
  assert.ok(args.includes(AGENTS) && args.includes("file:///dev/stdin"));
  assert.deepEqual(JSON.parse(input), { first, second });
  assert.equal(JSON.stringify(good.calls.map(([a]) => a)).includes(first.slice(6, 38)), false);
  const wrote = (x) => x.calls.some(([a]) => a[0] === "put-secret-value");
  // where there are none yet, there is nothing to give
  const none = asked([value(FEDERATION), value(FEDERATION)]);
  const plain = hub();
  assert.match(load(plain.run(0), plain.ask, Date.now, none.secrets), /^loaded/);
  assert.equal(wrote(none), false);
  // nor after a load that failed, or that a deploy may have undone
  for (const [status, more] of [[1, {}], [0, { moved: "12345\n" }], [0, { before: { queued: 1 } }]]) {
    const never = asked([both, both]);
    const at = hub(more);
    assert.throws(() => load(at.run(status), at.ask, Date.now, never.secrets));
    assert.equal(wrote(never), false);
  }
  // nor if somebody drew others while it ran: the Worker may have either
  const other = asked([both, value({ ...FEDERATION, REVIEW_ADDRESS: shownAddresses() }, "example-version-2")]);
  const meanwhile = hub();
  assert.throws(() => load(meanwhile.run(0), meanwhile.ask, Date.now, other.secrets), (e) => /was changed meanwhile.*Run this again$/.test(e.message) && !e.message.includes("@"));
  assert.equal(wrote(other), false);
  // a container that can't be read is loaded nowhere
  for (const [read, why] of [[failed("AccessDeniedException"), /could not read .*AccessDenied.*nothing was loaded/], [value(`not json ${first}`), /could not be read as JSON; nothing was loaded/]]) {
    const at = hub();
    assert.throws(() => load(at.run(0), at.ask, Date.now, asked([read]).secrets), (e) => why.test(e.message) && !e.message.includes("@"));
    assert.equal(at.state.loaded, false);
  }
  const typed = value({ ...FEDERATION, REVIEW_ADDRESS: `${first} typed@example.com` });
  for (const [reads, put, why] of [
    [[typed, typed], ok(), /the Worker has the new values, but .*family-identity-review may not.*Run this again: .*wasn't made here/],
    [[both, both], failed("ThrottlingException"), /the Worker has the new values, but .*family-identity-review may not.*Run this again: Throttling/],
    [[both, failed("AccessDeniedException")], ok(), /could not be read again.*Run this again: AccessDenied/],
  ]) {
    const at = hub();
    assert.throws(() => load(at.run(0), at.ask, Date.now, asked(reads, put).secrets), (e) => why.test(e.message) && !/@|typed/.test(e.message));
  }
});

test("our agents' addresses are ones that the test inbox takes", async () => {
  const { ours } = await import("../family-test-inbox/inbox.mjs");
  const tf = fs.readFileSync(fileURLToPath(new URL("../family-stage-test-inbox.tf", import.meta.url)), "utf8");
  const [, LOCAL_PART] = /local_part\s*= "([a-z]+)"/.exec(tf);
  const DOMAIN = `${/domain\s*= "([a-z-]+)\./.exec(tf)[1]}.dolphin-labs.dev`;
  for (const a of shownAddresses().split(" ")) assert.equal(ours(a, { DOMAIN, LOCAL_PART }), true);
});

/** A container that nobody changes. */
const still = () => current(JSON.stringify(FEDERATION));

/** GitHub, with runs in these states before the load and after it, and how many moved since. */
const hub = ({ before = {}, after = {}, moved = "", fails } = {}) => {
  const asked = [];
  const state = { loaded: false };
  const ask = ([url, ...rest]) => {
    const query = rest.at(-1);
    asked.push(`${url} ${query}`);
    if (fails && `${url} ${query}`.includes(fails)) return failed("example 403");
    const which = /[?&]status=([a-z_]+)/.exec(url)?.[1];
    if (query.includes('"completed"')) return ok("0\n"); // the one that runs is far down the list
    return which ? ok(`${(state.loaded ? after : before)[which] ?? 0}\n`) : ok(rest.includes("--paginate") ? moved : "");
  };
  const run = (status) => () => ((state.loaded = true), { status });
  return { asked, ask, state, run };
};

/** In the order that a run goes through them. */
const STATES = ["requested", "waiting", "pending", "queued", "in_progress"];

test("a deploy between two of its jobs, back from running to waiting, is seen by the first question", () => {
  const asked = [];
  let loaded = false;
  // running whenever a waiting one is asked for, and waiting whenever a running one is
  const ask = ([url, , query]) => (asked.push(url), ok(query.includes('"completed"') ? "1\n" : "0\n"));
  assert.throws(() => load(() => ((loaded = true), { status: 0 }), ask, Date.now, still), /run is going on.*nothing was loaded/);
  assert.equal(loaded, false);
  assert.equal(asked.length, 1);
});

test("a deploy that moves on while it is asked for is not missed", () => {
  // it goes one state further with each question, from wherever it is
  for (let start = 0; start < STATES.length; start++) {
    let at = start;
    const ask = ([url, , query]) => {
      if (query.includes('"completed"')) return ok("0\n");
      const here = url.includes(`status=${STATES[Math.min(at++, STATES.length - 1)]}&`);
      return ok(`${here ? 1 : 0}\n`);
    };
    let loaded = false;
    assert.throws(() => load(() => ((loaded = true), { status: 0 }), ask, Date.now, still), /run is going on/);
    assert.equal(loaded, false);
  }
});

test("a load says that it may be lost if a deploy ran before it or moved meanwhile", () => {
  const at = Date.parse("2026-01-02T03:04:05.678Z");
  const good = hub();
  assert.match(load(good.run(0), good.ask, () => at, still), /^loaded/);
  // everything that moved from a minute before it on
  assert.ok(good.asked.some((a) => a.includes('.updated_at >= "2026-01-02T03:03:05Z"')));
  // in whichever state it is, also one that was started again and stands far down the list
  for (const state of STATES) {
    const busy = hub({ before: { [state]: 1 } });
    assert.throws(() => load(busy.run(0), busy.ask, Date.now, still), /run is going on.*nothing was loaded/);
    assert.equal(busy.state.loaded, false);
    const late = hub({ after: { [state]: 1 } });
    assert.throws(() => load(late.run(0), late.ask, Date.now, still), /may be lost.*run this again/);
  }
  const silent = hub({ fails: "status=queued" });
  assert.throws(() => load(silent.run(0), silent.ask, Date.now, still), /could not see.*example 403.*nothing was loaded/);
  assert.equal(silent.state.loaded, false);
  const mute = hub({ fails: '"completed"' });
  assert.throws(() => load(mute.run(0), mute.ask, Date.now, still), /could not see.*nothing was loaded/);
  for (const h of [hub({ moved: "12345\n" }), hub({ moved: "12345\n67890\n" }), hub({ fails: "updated_at" })]) assert.throws(() => load(h.run(0), h.ask, Date.now, still), /may be lost/);
  const broken = hub();
  assert.throws(() => load(broken.run(1), broken.ask, Date.now, still), /the load failed/);
});

test("the loader takes what is drawn here", () => {
  const source = fs.readFileSync(fileURLToPath(new URL("./workers-stage-secrets.sh", import.meta.url)), "utf8");
  // Python's words for a named group, in JavaScript's
  const form = /^    review = r"(.+)"$/m.exec(source)[1].replace("(?P<", "(?<").replace(/\(\?P=(\w+)\)/g, "\\k<$1>");
  for (let i = 0; i < 20; i++) assert.match(shownAddresses(), new RegExp(`^(?:${form})$`));
});

test("an argument it does not know makes nothing", () => {
  const script = fileURLToPath(new URL("./family-identity-stage-key.mjs", import.meta.url));
  for (const args of [["app"], ["toString"], ["app-token", "more"], ["copies", "app-token"], ["app-token", "anew"], ["anew"], ["checks", "new"], ["review", "anew", "more"], ["load", "anew"]]) {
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
