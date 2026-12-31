// ../node_modules/.pnpm/aws4fetch@1.0.20/node_modules/aws4fetch/dist/aws4fetch.esm.mjs
var encoder = new TextEncoder();
var HOST_SERVICES = {
  appstream2: "appstream",
  cloudhsmv2: "cloudhsm",
  email: "ses",
  marketplace: "aws-marketplace",
  mobile: "AWSMobileHubService",
  pinpoint: "mobiletargeting",
  queue: "sqs",
  "git-codecommit": "codecommit",
  "mturk-requester-sandbox": "mturk-requester",
  "personalize-runtime": "personalize"
};
var UNSIGNABLE_HEADERS = /* @__PURE__ */ new Set([
  "authorization",
  "content-type",
  "content-length",
  "user-agent",
  "presigned-expires",
  "expect",
  "x-amzn-trace-id",
  "range",
  "connection"
]);
var AwsClient = class {
  constructor({ accessKeyId, secretAccessKey, sessionToken, service, region, cache, retries, initRetryMs }) {
    if (accessKeyId == null) throw new TypeError("accessKeyId is a required option");
    if (secretAccessKey == null) throw new TypeError("secretAccessKey is a required option");
    this.accessKeyId = accessKeyId;
    this.secretAccessKey = secretAccessKey;
    this.sessionToken = sessionToken;
    this.service = service;
    this.region = region;
    this.cache = cache || /* @__PURE__ */ new Map();
    this.retries = retries != null ? retries : 10;
    this.initRetryMs = initRetryMs || 50;
  }
  async sign(input, init) {
    if (input instanceof Request) {
      const { method, url, headers, body } = input;
      init = Object.assign({ method, url, headers }, init);
      if (init.body == null && headers.has("Content-Type")) {
        init.body = body != null && headers.has("X-Amz-Content-Sha256") ? body : await input.clone().arrayBuffer();
      }
      input = url;
    }
    const signer = new AwsV4Signer(Object.assign({ url: input.toString() }, init, this, init && init.aws));
    const signed = Object.assign({}, init, await signer.sign());
    delete signed.aws;
    try {
      return new Request(signed.url.toString(), signed);
    } catch (e) {
      if (e instanceof TypeError) {
        return new Request(signed.url.toString(), Object.assign({ duplex: "half" }, signed));
      }
      throw e;
    }
  }
  async fetch(input, init) {
    for (let i = 0; i <= this.retries; i++) {
      const fetched = fetch(await this.sign(input, init));
      if (i === this.retries) {
        return fetched;
      }
      const res = await fetched;
      if (res.status < 500 && res.status !== 429) {
        return res;
      }
      await new Promise((resolve) => setTimeout(resolve, Math.random() * this.initRetryMs * Math.pow(2, i)));
    }
    throw new Error("An unknown error occurred, ensure retries is not negative");
  }
};
var AwsV4Signer = class {
  constructor({ method, url, headers, body, accessKeyId, secretAccessKey, sessionToken, service, region, cache, datetime, signQuery, appendSessionToken, allHeaders, singleEncode }) {
    if (url == null) throw new TypeError("url is a required option");
    if (accessKeyId == null) throw new TypeError("accessKeyId is a required option");
    if (secretAccessKey == null) throw new TypeError("secretAccessKey is a required option");
    this.method = method || (body ? "POST" : "GET");
    this.url = new URL(url);
    this.headers = new Headers(headers || {});
    this.body = body;
    this.accessKeyId = accessKeyId;
    this.secretAccessKey = secretAccessKey;
    this.sessionToken = sessionToken;
    let guessedService, guessedRegion;
    if (!service || !region) {
      [guessedService, guessedRegion] = guessServiceRegion(this.url, this.headers);
    }
    this.service = service || guessedService || "";
    this.region = region || guessedRegion || "us-east-1";
    this.cache = cache || /* @__PURE__ */ new Map();
    this.datetime = datetime || (/* @__PURE__ */ new Date()).toISOString().replace(/[:-]|\.\d{3}/g, "");
    this.signQuery = signQuery;
    this.appendSessionToken = appendSessionToken || this.service === "iotdevicegateway";
    this.headers.delete("Host");
    if (this.service === "s3" && !this.signQuery && !this.headers.has("X-Amz-Content-Sha256")) {
      this.headers.set("X-Amz-Content-Sha256", "UNSIGNED-PAYLOAD");
    }
    const params = this.signQuery ? this.url.searchParams : this.headers;
    params.set("X-Amz-Date", this.datetime);
    if (this.sessionToken && !this.appendSessionToken) {
      params.set("X-Amz-Security-Token", this.sessionToken);
    }
    this.signableHeaders = ["host", ...this.headers.keys()].filter((header) => allHeaders || !UNSIGNABLE_HEADERS.has(header)).sort();
    this.signedHeaders = this.signableHeaders.join(";");
    this.canonicalHeaders = this.signableHeaders.map((header) => header + ":" + (header === "host" ? this.url.host : (this.headers.get(header) || "").replace(/\s+/g, " "))).join("\n");
    this.credentialString = [this.datetime.slice(0, 8), this.region, this.service, "aws4_request"].join("/");
    if (this.signQuery) {
      if (this.service === "s3" && !params.has("X-Amz-Expires")) {
        params.set("X-Amz-Expires", "86400");
      }
      params.set("X-Amz-Algorithm", "AWS4-HMAC-SHA256");
      params.set("X-Amz-Credential", this.accessKeyId + "/" + this.credentialString);
      params.set("X-Amz-SignedHeaders", this.signedHeaders);
    }
    if (this.service === "s3") {
      try {
        this.encodedPath = decodeURIComponent(this.url.pathname.replace(/\+/g, " "));
      } catch (e) {
        this.encodedPath = this.url.pathname;
      }
    } else {
      this.encodedPath = this.url.pathname.replace(/\/+/g, "/");
    }
    if (!singleEncode) {
      this.encodedPath = encodeURIComponent(this.encodedPath).replace(/%2F/g, "/");
    }
    this.encodedPath = encodeRfc3986(this.encodedPath);
    const seenKeys = /* @__PURE__ */ new Set();
    this.encodedSearch = [...this.url.searchParams].filter(([k]) => {
      if (!k) return false;
      if (this.service === "s3") {
        if (seenKeys.has(k)) return false;
        seenKeys.add(k);
      }
      return true;
    }).map((pair) => pair.map((p) => encodeRfc3986(encodeURIComponent(p)))).sort(([k1, v1], [k2, v2]) => k1 < k2 ? -1 : k1 > k2 ? 1 : v1 < v2 ? -1 : v1 > v2 ? 1 : 0).map((pair) => pair.join("=")).join("&");
  }
  async sign() {
    if (this.signQuery) {
      this.url.searchParams.set("X-Amz-Signature", await this.signature());
      if (this.sessionToken && this.appendSessionToken) {
        this.url.searchParams.set("X-Amz-Security-Token", this.sessionToken);
      }
    } else {
      this.headers.set("Authorization", await this.authHeader());
    }
    return {
      method: this.method,
      url: this.url,
      headers: this.headers,
      body: this.body
    };
  }
  async authHeader() {
    return [
      "AWS4-HMAC-SHA256 Credential=" + this.accessKeyId + "/" + this.credentialString,
      "SignedHeaders=" + this.signedHeaders,
      "Signature=" + await this.signature()
    ].join(", ");
  }
  async signature() {
    const date = this.datetime.slice(0, 8);
    const cacheKey = [this.secretAccessKey, date, this.region, this.service].join();
    let kCredentials = this.cache.get(cacheKey);
    if (!kCredentials) {
      const kDate = await hmac("AWS4" + this.secretAccessKey, date);
      const kRegion = await hmac(kDate, this.region);
      const kService = await hmac(kRegion, this.service);
      kCredentials = await hmac(kService, "aws4_request");
      this.cache.set(cacheKey, kCredentials);
    }
    return buf2hex(await hmac(kCredentials, await this.stringToSign()));
  }
  async stringToSign() {
    return [
      "AWS4-HMAC-SHA256",
      this.datetime,
      this.credentialString,
      buf2hex(await hash(await this.canonicalString()))
    ].join("\n");
  }
  async canonicalString() {
    return [
      this.method.toUpperCase(),
      this.encodedPath,
      this.encodedSearch,
      this.canonicalHeaders + "\n",
      this.signedHeaders,
      await this.hexBodyHash()
    ].join("\n");
  }
  async hexBodyHash() {
    let hashHeader = this.headers.get("X-Amz-Content-Sha256") || (this.service === "s3" && this.signQuery ? "UNSIGNED-PAYLOAD" : null);
    if (hashHeader == null) {
      if (this.body && typeof this.body !== "string" && !("byteLength" in this.body)) {
        throw new Error("body must be a string, ArrayBuffer or ArrayBufferView, unless you include the X-Amz-Content-Sha256 header");
      }
      hashHeader = buf2hex(await hash(this.body || ""));
    }
    return hashHeader;
  }
};
async function hmac(key, string) {
  const cryptoKey = await crypto.subtle.importKey(
    "raw",
    typeof key === "string" ? encoder.encode(key) : key,
    { name: "HMAC", hash: { name: "SHA-256" } },
    false,
    ["sign"]
  );
  return crypto.subtle.sign("HMAC", cryptoKey, encoder.encode(string));
}
async function hash(content) {
  return crypto.subtle.digest("SHA-256", typeof content === "string" ? encoder.encode(content) : content);
}
var HEX_CHARS = ["0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "a", "b", "c", "d", "e", "f"];
function buf2hex(arrayBuffer) {
  const buffer = new Uint8Array(arrayBuffer);
  let out = "";
  for (let idx = 0; idx < buffer.length; idx++) {
    const n = buffer[idx];
    out += HEX_CHARS[n >>> 4 & 15];
    out += HEX_CHARS[n & 15];
  }
  return out;
}
function encodeRfc3986(urlEncodedStr) {
  return urlEncodedStr.replace(/[!'()*]/g, (c) => "%" + c.charCodeAt(0).toString(16).toUpperCase());
}
function guessServiceRegion(url, headers) {
  const { hostname, pathname } = url;
  if (hostname.endsWith(".on.aws")) {
    const match2 = hostname.match(/^[^.]{1,63}\.lambda-url\.([^.]{1,63})\.on\.aws$/);
    return match2 != null ? ["lambda", match2[1] || ""] : ["", ""];
  }
  if (hostname.endsWith(".r2.cloudflarestorage.com")) {
    return ["s3", "auto"];
  }
  if (hostname.endsWith(".backblazeb2.com")) {
    const match2 = hostname.match(/^(?:[^.]{1,63}\.)?s3\.([^.]{1,63})\.backblazeb2\.com$/);
    return match2 != null ? ["s3", match2[1] || ""] : ["", ""];
  }
  const match = hostname.replace("dualstack.", "").match(/([^.]{1,63})\.(?:([^.]{0,63})\.)?amazonaws\.com(?:\.cn)?$/);
  let service = match && match[1] || "";
  let region = match && match[2];
  if (region === "us-gov") {
    region = "us-gov-west-1";
  } else if (region === "s3" || region === "s3-accelerate") {
    region = "us-east-1";
    service = "s3";
  } else if (service === "iot") {
    if (hostname.startsWith("iot.")) {
      service = "execute-api";
    } else if (hostname.startsWith("data.jobs.iot.")) {
      service = "iot-jobs-data";
    } else {
      service = pathname === "/mqtt" ? "iotdevicegateway" : "iotdata";
    }
  } else if (service === "autoscaling") {
    const targetPrefix = (headers.get("X-Amz-Target") || "").split(".")[0];
    if (targetPrefix === "AnyScaleFrontendService") {
      service = "application-autoscaling";
    } else if (targetPrefix === "AnyScaleScalingPlannerFrontendService") {
      service = "autoscaling-plans";
    }
  } else if (region == null && service.startsWith("s3-")) {
    region = service.slice(3).replace(/^fips-|^external-1/, "");
    service = "s3";
  } else if (service.endsWith("-fips")) {
    service = service.slice(0, -5);
  } else if (region && /-\d$/.test(service) && !/-\d$/.test(region)) {
    [service, region] = [region, service];
  }
  return [HOST_SERVICES[service] || service, region || ""];
}

// src/record.ts
var LEDGER_PREFIX = "erasures/";
var VERIFIED_PREFIX = "verified/";
var DEADLINE_MS = 30 * 864e5;
var SHAPE = {
  photos: /^gear-photos\/[0-9a-f]{32}(?:\.[1-9][0-9]{0,8})?\/$/,
  own: /^own-shows\/[a-z0-9-]{1,64}(?:\.[1-9][0-9]{0,8})?\/$/,
  // Never `owners/retired/…`: those stay.
  claims: /^owners\/[0-9a-f]{64}\/$/
};
var ID = /^[0-9a-f]{32}$/;
var MAX_SCOPE = 2e3;
var CONTEXT = "lights-erasure-v1\n";
var bytesOf = (text2) => new TextEncoder().encode(CONTEXT + text2);
function fromBase64(text2) {
  const s = atob(text2.trim().replaceAll("-", "+").replaceAll("_", "/"));
  const out = new Uint8Array(s.length);
  for (let i = 0; i < s.length; i++) out[i] = s.charCodeAt(i);
  return out;
}
var recordKey = (id) => `${LEDGER_PREFIX}${id}.json`;
var time = (v) => Number.isSafeInteger(v) && v > 0;
function faultOf(r) {
  if (r?.v !== 1) return "version";
  if (typeof r.id !== "string" || !ID.test(r.id)) return "id";
  if (!time(r.askedMs) || !time(r.committedMs) || !time(r.dueMs)) return "times";
  if (r.committedMs < r.askedMs || r.dueMs !== r.askedMs + DEADLINE_MS) return "times";
  if (!Array.isArray(r.scope) || r.scope.length > MAX_SCOPE) return "scope";
  for (const t of r.scope)
    if (typeof t?.prefix !== "string" || !SHAPE[t.archive]?.test(t.prefix)) return "prefix";
  return null;
}
async function openRecord(key, body, publicKey) {
  try {
    const sealed = JSON.parse(body);
    if (typeof sealed.record !== "string" || typeof sealed.sig !== "string")
      return { refused: "shape" };
    const k = await crypto.subtle.importKey(
      "raw",
      fromBase64(publicKey),
      { name: "Ed25519" },
      false,
      ["verify"]
    );
    const good = await crypto.subtle.verify(
      { name: "Ed25519" },
      k,
      fromBase64(sealed.sig),
      bytesOf(sealed.record)
    );
    if (!good) return { refused: "signature" };
    const record = JSON.parse(sealed.record);
    const fault = faultOf(record);
    if (fault) return { refused: fault };
    if (key !== recordKey(record.id)) return { refused: "name" };
    return { ok: record };
  } catch {
    return { refused: "unreadable" };
  }
}

// src/job.ts
var DAY_MS = 864e5;
var archiveOf = (o, name) => {
  const archive = o.archives[name];
  if (!archive) throw new Error(`no ${name} archive is set up`);
  return archive;
};
var needsAPerson = (r) => r.late.length + r.refused.length > 0 || r.braked || r.owedLate;
function purgeFrom(r, holdMs, warnMs) {
  return Math.max(r.committedMs, Math.min(r.committedMs + holdMs, r.dueMs - warnMs - DAY_MS));
}
async function readLedger(o) {
  const records = [];
  const refused = [];
  let after;
  do {
    const page = await o.ledger.list(LEDGER_PREFIX, after);
    for (const key of page.keys) {
      const body = await o.ledger.get(key);
      if (body === null) continue;
      const a = await openRecord(key, body, o.publicKey);
      if ("ok" in a) records.push(a.ok);
      else refused.push({ key, why: a.refused });
    }
    after = page.next;
  } while (after);
  records.sort((a, b) => a.dueMs - b.dueMs || (a.id < b.id ? -1 : 1));
  return { records, refused };
}
async function* allVersions(bucket, prefix) {
  let after;
  do {
    const page = await bucket.versions(prefix, after);
    yield page.versions;
    after = page.next;
  } while (after);
}
var recordEnds = (r) => Math.max(r.dueMs - DAY_MS, r.committedMs + 2 * DAY_MS);
async function countLeft(o, r) {
  let n = 0;
  for (const t of r.scope)
    for await (const page of allVersions(archiveOf(o, t.archive), t.prefix)) n += page.length;
  return n;
}
async function purge(o, r) {
  let removed = 0;
  let errors = 0;
  const stopped = () => o.stopAt !== void 0 && o.now() >= o.stopAt;
  for (const t of r.scope) {
    try {
      const bucket = archiveOf(o, t.archive);
      const queue = [];
      for await (const page of allVersions(bucket, t.prefix)) queue.push(...page);
      const kept = /* @__PURE__ */ new Set();
      const takeAway = async (list) => {
        let next = 0;
        const worker = async () => {
          for (let v = list[next++]; v && !stopped(); v = list[next++])
            try {
              await bucket.remove(v.key, v.versionId);
              removed++;
            } catch {
              errors++;
              kept.add(v.key);
            }
        };
        await Promise.all(Array.from({ length: o.parallel ?? 8 }, worker));
      };
      await takeAway(queue.filter((v) => !v.marker));
      await takeAway(queue.filter((v) => v.marker && !kept.has(v.key)));
    } catch {
      errors++;
    }
    if (stopped()) break;
  }
  return { removed, errors };
}
async function runErasures(o) {
  const holdMs = o.holdMs ?? 3 * DAY_MS;
  const warnMs = o.warnMs ?? 2 * DAY_MS;
  let oldestOwedMs2 = null;
  let siteUnread = false;
  if (o.oldestOwedMs)
    try {
      oldestOwedMs2 = await o.oldestOwedMs();
    } catch {
      siteUnread = true;
    }
  const { records, refused } = await readLedger(o);
  const now = o.now();
  const report = {
    records: [],
    refused,
    late: [],
    braked: false,
    removed: 0,
    oldestOwedMs: oldestOwedMs2,
    siteUnread,
    owedLate: oldestOwedMs2 !== null && oldestOwedMs2 > (o.owedMs ?? DAY_MS)
  };
  const due = [];
  const of = /* @__PURE__ */ new Map();
  for (const r of records) {
    const line = {
      id: r.id,
      committedMs: r.committedMs,
      dueMs: r.dueMs,
      state: "unread",
      removed: 0,
      left: 0,
      errors: 0
    };
    of.set(r.id, line);
    report.records.push(line);
    const open = now >= purgeFrom(r, holdMs, warnMs);
    try {
      line.left = await countLeft(o, r);
      line.state = !open ? "held" : line.left ? "left" : "gone";
      if (open && line.left) due.push(r);
    } catch {
      line.errors++;
      if (open && r.scope.some((t) => o.archives[t.archive])) due.push(r);
    }
  }
  report.braked = due.length > (o.maxRecords ?? 25);
  if (!report.braked && !o.dryRun)
    for (const r of due) {
      if (o.stopAt !== void 0 && o.now() >= o.stopAt) break;
      const line = of.get(r.id);
      const done = await purge(o, r);
      line.removed = done.removed;
      line.errors += done.errors;
      report.removed += done.removed;
      try {
        line.left = await countLeft(o, r);
        line.state = line.left ? "left" : "gone";
      } catch {
        line.errors++;
        line.state = "unread";
      }
    }
  for (const line of report.records) {
    if (line.state === "gone") {
      if (o.dryRun) continue;
      try {
        await o.ledger.putOnce(
          `${VERIFIED_PREFIX}${line.id}.json`,
          JSON.stringify({ v: 1, id: line.id, dueMs: line.dueMs, verifiedMs: o.now() })
        );
        if (o.now() < recordEnds(line)) continue;
        const key = recordKey(line.id);
        const all = [];
        for await (const page of allVersions(o.ledger, key)) all.push(...page);
        for (const v of all) await o.ledger.remove(key, v.versionId);
      } catch {
        line.errors++;
      }
    } else if (o.now() >= line.dueMs - warnMs) report.late.push(line.id);
  }
  return report;
}

// src/s3.ts
var S3Error = class extends Error {
  status;
  constructor(what, status) {
    super(`S3 ${what} answered ${status}`);
    this.status = status;
  }
};
var TooLarge = class extends Error {
};
async function counted(r, max) {
  const over = async () => {
    await r.body?.cancel();
    return new TooLarge(`S3 holds more than ${max} bytes there`);
  };
  if (Number(r.headers.get("content-length") ?? 0) > max) throw await over();
  const parts = [];
  let size = 0;
  const reader = r.body?.getReader();
  for (; ; ) {
    const got = await reader?.read();
    if (!got || got.done) break;
    size += got.value.byteLength;
    if (size > max) {
      await reader?.cancel();
      throw new TooLarge(`S3 holds more than ${max} bytes there`);
    }
    parts.push(got.value);
  }
  const all = new Uint8Array(size);
  let at = 0;
  for (const p of parts) {
    all.set(p, at);
    at += p.byteLength;
  }
  return new TextDecoder().decode(all);
}
var entities = { amp: "&", lt: "<", gt: ">", quot: '"', apos: "'" };
var text = (s) => s.replace(/&(amp|lt|gt|quot|apos);/g, (_, e) => entities[e]);
function field(xml, name) {
  const m = new RegExp(`<${name}>([^<]*)</${name}>`).exec(xml);
  return m ? text(m[1]) : null;
}
var decoded = (s) => decodeURIComponent(s.replaceAll("+", " "));
function entries(xml, root, names) {
  if (!new RegExp(`<${root}[\\s>]`).test(xml) || !xml.includes(`</${root}>`))
    throw new Error(`S3 answered something that is not a ${root}`);
  return [...xml.matchAll(new RegExp(`<(${names})>([\\s\\S]*?)</\\1>`, "g"))].map((m) => ({
    name: m[1],
    body: m[2]
  }));
}
function keyOf(body, prefix) {
  const raw = field(body, "Key");
  const key = raw === null ? null : decoded(raw);
  if (key === null || !key.startsWith(prefix))
    throw new Error("S3 listed a key outside the prefix asked for");
  return key;
}
function truncated(xml) {
  const t = field(xml, "IsTruncated");
  if (t !== "true" && t !== "false") throw new Error("S3 did not say whether its list is whole");
  return t === "true";
}
function s3Bucket(config, bucket) {
  const client = new AwsClient({
    accessKeyId: config.accessKeyId,
    secretAccessKey: config.secretAccessKey,
    ...config.sessionToken ? { sessionToken: config.sessionToken } : {},
    region: config.region,
    service: "s3",
    retries: config.retries ?? 2,
    ...config.firstWaitMs ? { initRetryMs: config.firstWaitMs } : {}
  });
  const local = config.endpoint?.startsWith("http://127.0.0.1:") ? config.endpoint.replace(/\/$/, "") : null;
  const base = local ? `${local}/s3/${bucket}/` : `https://${bucket}.s3.${config.region}.amazonaws.com/`;
  const send = (path, query, init = {}) => {
    const q = new URLSearchParams(query).toString();
    return client.fetch(base + path + (q ? `?${q}` : ""), {
      ...init,
      signal: AbortSignal.timeout(config.timeoutMs ?? 3e4)
    });
  };
  const listed = async (query) => {
    const r = await send("", { ...query, "encoding-type": "url" });
    const body = await r.text();
    if (!r.ok) throw new S3Error("list", r.status);
    return body;
  };
  return {
    async list(prefix, after, max) {
      const xml = await listed({
        "list-type": "2",
        prefix,
        ...max === void 0 ? {} : { "max-keys": String(max) },
        ...after ? { "continuation-token": after } : {}
      });
      const keys = entries(xml, "ListBucketResult", "Contents").map((e) => keyOf(e.body, prefix));
      if (!truncated(xml)) return { keys };
      const next = field(xml, "NextContinuationToken");
      if (!next) throw new Error("S3 cut its list short and did not say where to go on");
      return { keys, next };
    },
    async versions(prefix, after) {
      const xml = await listed({
        versions: "",
        prefix,
        ...after ? { "key-marker": after.key, "version-id-marker": after.versionId } : {}
      });
      const versions = entries(xml, "ListVersionsResult", "Version|DeleteMarker").map((e) => {
        const versionId2 = field(e.body, "VersionId");
        if (!versionId2) throw new Error("S3 listed a version with no id");
        return { key: keyOf(e.body, prefix), versionId: versionId2, marker: e.name === "DeleteMarker" };
      });
      if (!truncated(xml)) return { versions };
      const key = field(xml, "NextKeyMarker");
      const versionId = field(xml, "NextVersionIdMarker");
      if (!key || !versionId)
        throw new Error("S3 cut its list short and did not say where to go on");
      return { versions, next: { key: decoded(key), versionId } };
    },
    async get(key, max) {
      const r = await send(key, {});
      if (r.status === 404) return null;
      if (!r.ok) throw new S3Error("get", r.status);
      return max === void 0 ? r.text() : counted(r, max);
    },
    async putOnce(key, body) {
      const r = await send(
        key,
        {},
        {
          method: "PUT",
          body,
          headers: { "content-type": "application/json", "if-none-match": "*" }
        }
      );
      await r.body?.cancel();
      if (r.status === 412) return false;
      if (!r.ok) throw new S3Error("put", r.status);
      return true;
    },
    async remove(key, versionId) {
      const r = await send(key, versionId === void 0 ? {} : { versionId }, { method: "DELETE" });
      await r.body?.cancel();
      if (!r.ok) throw new S3Error("delete", r.status);
    }
  };
}

// src/index.ts
var setting = (name) => {
  const v = process.env[name];
  if (!v) throw new Error(`${name} is not set`);
  return v;
};
var amount = (name) => {
  const v = process.env[name];
  if (v === void 0 || v === "") return void 0;
  const n = Number(v);
  if (!Number.isFinite(n) || n < 0) throw new Error(`${name} is not a number`);
  return n;
};
async function oldestOwedMs(url, from) {
  const headers = {};
  const secret = process.env.ERASURE_ACCESS_SECRET_ID;
  if (secret) {
    const local = from.endpoint?.startsWith("http://127.0.0.1:") ? from.endpoint : null;
    const r2 = await new AwsClient({
      accessKeyId: from.accessKeyId,
      secretAccessKey: from.secretAccessKey,
      ...from.sessionToken ? { sessionToken: from.sessionToken } : {},
      region: from.region,
      service: "secretsmanager",
      retries: 2
    }).fetch(
      local ? `${local}/secretsmanager` : `https://secretsmanager.${from.region}.amazonaws.com/`,
      {
        method: "POST",
        headers: {
          "content-type": "application/x-amz-json-1.1",
          "x-amz-target": "secretsmanager.GetSecretValue"
        },
        body: JSON.stringify({ SecretId: secret }),
        signal: AbortSignal.timeout(2e4)
      }
    );
    if (!r2.ok) throw new Error(`the Access token was not read: ${r2.status}`);
    const token = JSON.parse((await r2.json()).SecretString);
    headers["cf-access-client-id"] = token.client_id;
    headers["cf-access-client-secret"] = token.client_secret;
  }
  const r = await fetch(url, {
    headers,
    redirect: "manual",
    signal: AbortSignal.timeout(2e4)
  });
  if (r.status !== 200) throw new Error(`the site answered ${r.status}`);
  const seconds = (await r.json()).erasures?.oldestOwedSeconds;
  if (typeof seconds !== "number" || !Number.isFinite(seconds))
    throw new Error("the site did not say how old its oldest owed record is");
  return seconds * 1e3;
}
function metricLine(site, r, now, dryRun = false) {
  const count = (state) => r.records.filter((x) => x.state === state).length;
  const metrics = {
    Runs: 1,
    Late: r.late.length,
    Refused: r.refused.length,
    Braked: r.braked ? 1 : 0,
    Left: count("left") + count("unread"),
    Held: count("held"),
    Gone: count("gone"),
    Removed: r.removed,
    OldestOwedHours: Math.round((r.oldestOwedMs ?? 0) / 36e4) / 10,
    OwedLate: r.owedLate ? 1 : 0,
    SiteUnread: r.siteUnread ? 1 : 0
  };
  return JSON.stringify({
    _aws: {
      Timestamp: now,
      CloudWatchMetrics: [
        {
          Namespace: "LightsErasure",
          Dimensions: [["Site"]],
          Metrics: Object.keys(metrics).map((Name) => ({ Name, Unit: "Count" }))
        }
      ]
    },
    Site: site,
    dryRun,
    ...metrics,
    late: r.late,
    refused: r.refused,
    records: r.records.filter((x) => x.state !== "gone" || x.removed)
  });
}
function looksOnly() {
  const v = setting("ERASURE_DRY_RUN");
  if (v !== "0" && v !== "1") throw new Error("ERASURE_DRY_RUN is not 1 (look only) or 0 (remove)");
  return v === "1";
}
async function handler(_event, context) {
  const from = {
    accessKeyId: setting("AWS_ACCESS_KEY_ID"),
    secretAccessKey: setting("AWS_SECRET_ACCESS_KEY"),
    sessionToken: process.env.AWS_SESSION_TOKEN,
    region: setting("ERASURE_REGION"),
    endpoint: process.env.ERASURE_ENDPOINT,
    retries: 7,
    firstWaitMs: 200
  };
  const dryRun = looksOnly();
  const day = 864e5;
  const days = (name) => {
    const n = amount(name);
    return n === void 0 ? {} : { ms: n * day };
  };
  const hold = days("ERASURE_HOLD_DAYS").ms;
  const warn = days("ERASURE_WARN_DAYS").ms;
  const max = amount("ERASURE_MAX_RECORDS");
  const health = process.env.ERASURE_HEALTH_URL;
  const claims = process.env.ERASURE_CLAIMS_BUCKET;
  const left = context?.getRemainingTimeInMillis?.();
  const report = await runErasures({
    ledger: s3Bucket(from, setting("ERASURE_LEDGER")),
    archives: {
      photos: s3Bucket(from, setting("ERASURE_PHOTOS_ARCHIVE")),
      own: s3Bucket(from, setting("ERASURE_OWN_ARCHIVE")),
      ...claims ? { claims: s3Bucket(from, claims) } : {}
    },
    publicKey: setting("ERASURE_PUBLIC_KEY"),
    now: Date.now,
    dryRun,
    ...hold === void 0 ? {} : { holdMs: hold },
    ...warn === void 0 ? {} : { warnMs: warn },
    ...health ? { oldestOwedMs: () => oldestOwedMs(health, from) } : {},
    ...max === void 0 ? {} : { maxRecords: max },
    // Two minutes kept for the last listing and the report.
    ...left === void 0 ? {} : { stopAt: Date.now() + left - 12e4 }
  });
  console.log(metricLine(setting("ERASURE_SITE"), report, Date.now(), dryRun));
  if (needsAPerson(report)) throw new Error("an erasure needs a person: see the line above");
  return report;
}
export {
  handler,
  metricLine
};
