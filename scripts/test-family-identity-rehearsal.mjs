// scripts/family-identity-rehearsal.mjs: it touches the rehearsal's Worker alone, tells no secret, and says when something is left.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { draw, load, make, next, notOurs, publicHalf, remove, RESTORES, WORKER } from "./family-identity-rehearsal.mjs";

const ISSUER = "https://family-identity-rehearsal.dolphin-labs.dev/aws-federation";
const text = (name, value) => ({ name, type: "plain_text", text: value });
const shut = [text("AWS_FEDERATION_ISSUER", ISSUER), text("AWS_FEDERATION_SUBJECT", "family-identity-rehearsal:key-broker")];
/** Staging's, as its Worker says them. */
const staging = [
  text("AWS_FEDERATION_ISSUER", "https://family-identity-stage.dolphin-labs.dev/aws-federation"),
  text("AWS_FEDERATION_SUBJECT", "family-identity-stage:key-broker"),
  text("AWS_LOCKS_TABLE", "family-stage-key-locks"),
  text("FAMILY_NOTE_KEYS", `family-stage:${"a".repeat(64)}`),
];

/** AWS with two containers, as the CLI answers. `calls`: arguments and stdin of each. */
function aws(stored = {}) {
  const calls = [];
  const ok = (stdout) => ({ status: 0, stdout, stderr: "" });
  const run = (args, { input = "", env = {} } = {}) => {
    calls.push({ args, input, env });
    const name = args[args.indexOf("--secret-id") + 1];
    if (args[0] === "sts") return ok("AKIAEXAMPLE example-secret example-token\n");
    if (args[1] === "describe-secret") return ok(`${stored[name] === undefined ? 0 : 1}\n`);
    if (args[1] === "put-secret-value") return (stored[name] = input), ok(`${name}\n`);
    if (name === "cloudflare-workers-deploy-token") return ok("example-cloudflare-token\n");
    return stored[name] === undefined ? { status: 254, stdout: "", stderr: "ResourceNotFoundException" } : ok(stored[name]);
  };
  return { run, calls, stored };
}

/** Cloudflare with these Workers. `asked`: method, path and body of each request. */
function cloudflare(workers, { stores = [], deletes = true, more = 0 } = {}) {
  const asked = [];
  const answer = (status, body) => Response.json({ success: status < 300, errors: [], ...body }, { status });
  const send = async (url, { method, body }) => {
    const { pathname } = new URL(url);
    asked.push([method, pathname.split("/workers")[1], body && JSON.parse(body)]);
    const [, name, what] = /\/scripts\/([^/]+)(?:\/(\w+))?$/.exec(pathname) ?? [];
    if (pathname.endsWith("/namespaces")) return answer(200, { result: stores, ...(more !== null && { result_info: { total_count: stores.length + more } }) });
    if (!workers[name]) return answer(404, { errors: [{ code: 10007 }] });
    if (method === "DELETE") return deletes && delete workers[name], answer(200, { result: null });
    return answer(200, { result: what === "settings" ? { bindings: workers[name] } : {} });
  };
  return { send, asked };
}
const filled = async () => {
  const a = aws();
  await make({ aws: a.run, account: "111122223333" });
  return a;
};
const changes = (asked) => asked.filter(([method]) => method !== "GET");

test("it draws everything anew, says public halves alone, and puts no secret on a command line", async () => {
  const a = aws();
  const said = await make({ aws: a.run, account: "111122223333" });
  const own = JSON.parse(a.stored["family-rehearsal/identity"]);
  const fill = JSON.parse(a.stored["family-rehearsal/fill"]);
  const secrets = [...Object.values(own.worker), ...own.next, ...Object.values(fill)].flatMap((v) => [v, v.split(":").at(-1)]);
  for (const s of secrets) {
    assert.ok(!said.includes(s));
    assert.ok(a.calls.every(({ args }) => !args.join(" ").includes(s)));
  }
  assert.ok(said.includes(publicHalf(fill.REHEARSAL_FAMILY_KEY)));
  // the test key is a key of its own, lies with the filling program's alone, and only its public half is said
  assert.match(fill.REHEARSAL_TEST_KEY, /^family-rehearsal-test:[0-9a-f]{64}$/);
  assert.ok(said.includes(publicHalf(fill.REHEARSAL_TEST_KEY)));
  assert.ok(!a.stored["family-rehearsal/identity"].includes("family-rehearsal-test"));
  const seeds = [...Object.values(own.worker), ...own.next, fill.REHEARSAL_FAMILY_KEY].map((v) => v.split(":").at(-1));
  assert.ok(!seeds.includes(fill.REHEARSAL_TEST_KEY.split(":")[1]));
  assert.equal(new Set([own.worker.COPIES_SIGNING_KEY, ...own.next].map((k) => k.split(":")[1])).size, RESTORES + 1);
  assert.equal(new Set([own.worker.COPIES_SIGNING_KEY, ...own.next].map((k) => k.split(":")[0])).size, RESTORES + 1);
  // both sides have the same four accounts, in the two forms
  const { fixed, shown } = JSON.parse(fill.REHEARSAL_ACCOUNTS);
  assert.equal(own.worker.CHECK_ACCOUNTS, fixed.map((f) => `${f.address} ${f.code}`).join("\n"));
  assert.equal(own.worker.REVIEW_ADDRESS, shown.join(" "));
  // the filling program's goes into Family's account, the Worker's stays in this one
  const put = (name) => a.calls.find(({ args }) => args[1] === "put-secret-value" && args.includes(name));
  assert.equal(put("family-rehearsal/fill").env.AWS_SESSION_TOKEN, "example-token");
  assert.equal(put("family-rehearsal/identity").env.AWS_SESSION_TOKEN, undefined);
  // two draws have nothing in common
  const again = await draw();
  assert.ok(!Object.values(again.own.worker).some((v) => secrets.includes(v)));
});

test("it makes nothing beside what is there, and nothing without a session in Family's account", async () => {
  for (const name of ["family-rehearsal/identity", "family-rehearsal/fill"]) {
    const a = aws({ [name]: "{}" });
    await assert.rejects(make({ aws: a.run, account: "111122223333" }), /already has a value; nothing was made/);
    assert.ok(a.calls.every(({ args }) => args[1] !== "put-secret-value"));
  }
  const none = aws();
  const run = (args, more) => (args[0] === "sts" ? { status: 254, stdout: "", stderr: "AccessDenied" } : none.run(args, more));
  await assert.rejects(make({ aws: run, account: "111122223333" }), /no session in the Family account: AccessDenied/);
  assert.equal(none.calls.length, 0);
});

test("staging's Worker under this name is neither loaded nor deleted, nor one that says nothing of itself", async () => {
  const a = await filled();
  const each = [
    staging,
    [],
    // its issuer alone, and one of staging's settings beside the right ones
    [text("AWS_FEDERATION_ISSUER", ISSUER)],
    ...staging.slice(1).map((b) => [...shut.filter((s) => s.name !== b.name), b]),
  ];
  for (const bindings of each) {
    assert.ok(notOurs(bindings));
    const cf = cloudflare({ [WORKER]: bindings });
    for (const act of [load, (o) => next("1", o), (o) => remove(WORKER, o)])
      await assert.rejects(act({ aws: a.run, send: cf.send }), /is not the rehearsal's/);
    assert.deepEqual(changes(cf.asked), []);
  }
  assert.equal(notOurs(shut), null);
});

test("what it asks of Cloudflare is about this one Worker, and no argument changes that", async () => {
  const a = await filled();
  const workers = { [WORKER]: shut, "family-identity-stage": staging };
  const cf = cloudflare(workers);
  const o = { aws: a.run, send: cf.send };
  assert.match(await load(o), /APP_TOKEN_KEY, .*REVIEW_ADDRESS/);
  assert.match(await next("2", o), /family-rehearsal-copies-2:[0-9a-f]{64}/);
  // loaded again, in the middle of a try: the key in use, and none that has signed before
  const signs = () => cf.asked.findLast(([, , body]) => body?.name === "COPIES_SIGNING_KEY")[2].text;
  const ready = JSON.parse(a.stored["family-rehearsal/identity"]).next;
  await load(o);
  assert.equal(signs(), ready[1]);
  await assert.rejects(next("1", o), /key 1 has signed before/);
  // the same again does what was left, and changes nothing else
  await next("2", o);
  assert.equal(signs(), ready[1]);
  for (const no of ["", "0", "9", "family-identity-stage"]) await assert.rejects(next(no, o), /1 to 8/);
  for (const no of [undefined, "", "family-identity-stage", `${WORKER} `]) await assert.rejects(remove(no, o), /type the Worker's name/);
  assert.match(await remove(WORKER, o), /is gone, with its stores/);
  assert.deepEqual(Object.keys(workers), ["family-identity-stage"]);
  for (const [, path] of cf.asked) assert.ok(path.startsWith(`/scripts/${WORKER}`) || path === "/durable_objects/namespaces", path);
  // the key for a restore is one that lay ready, and the Worker got it by its name alone
  const own = JSON.parse(a.stored["family-rehearsal/identity"]);
  const [, , last] = cf.asked.findLast(([method]) => method === "PUT");
  assert.deepEqual(last, { name: "COPIES_SIGNING_KEY", text: own.next[1], type: "secret_text" });
});

test("a key that can't be noted as in use isn't loaded", async () => {
  const a = await filled();
  const cf = cloudflare({ [WORKER]: shut });
  const run = (args, more) => (args[1] === "put-secret-value" ? { status: 254, stdout: "", stderr: "Throttling" } : a.run(args, more));
  await assert.rejects(next("1", { aws: run, send: cf.send }), /nothing was changed/);
  assert.deepEqual(changes(cf.asked), []);
});

test("a deletion that isn't whole is said, and one that was done already is no fault", async () => {
  const a = await filled();
  const kept = cloudflare({ [WORKER]: shut }, { deletes: false });
  await assert.rejects(remove(WORKER, { aws: a.run, send: kept.send }), /it is still there/);
  const stores = cloudflare({ [WORKER]: shut }, { stores: [{ script: WORKER, class: "Ledger" }] });
  await assert.rejects(remove(WORKER, { aws: a.run, send: stores.send }), /a store of its is still there/);
  for (const more of [1, null]) {
    const many = cloudflare({ [WORKER]: shut }, { stores: [{ script: "another", class: "Ledger" }], more });
    await assert.rejects(remove(WORKER, { aws: a.run, send: many.send }), /isn't known/);
  }
  assert.match(await remove(WORKER, { aws: a.run, send: cloudflare({}).send }), /any more$/);
  await assert.rejects(load({ aws: a.run, send: cloudflare({}).send }), /there is no Worker/);
});

test("the names stand in Terraform as they stand here", () => {
  const tf = readFileSync(new URL("../family-identity-rehearsal.tf", import.meta.url), "utf8");
  assert.ok(tf.includes(`worker   = "${WORKER}"`));
  for (const name of ["family-rehearsal/identity", "family-rehearsal/fill"]) assert.ok(tf.includes(`= "${name}"`));
});
