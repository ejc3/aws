"""run-cloud-broker: leases on run.cloud simulators for CI, without handing CI the run.cloud key. See run-cloud-broker.tf.

A caller (a GitHub Actions job) proves who it is with a GitHub OIDC token, asks for a LEASE of N minutes, and gets a
lease token. It then points the `runcloud` CLI (or @run-cloud/sdk) at this function's URL with the lease token in place
of RUN_CLOUD_API_KEY. The broker forwards only what one simulator session needs, adding the real key itself:

  POST   /v1/leases                 {"minutes": 20, "platform": "ios"}   GitHub OIDC token -> {lease_id, token, ...}
  GET    /v1/leases/{id}                                                 lease token -> the lease
  POST   /v1/leases/{id}/renew      {"minutes": 10}                      lease token -> the lease, later expiry
  DELETE /v1/leases/{id}                                                 lease token -> session deleted, lease ended

  /run-cloud/...                    the run.cloud API, for this lease only (lease token as the Bearer):
    POST   /run-cloud/{platform}            create: one session per lease; timeouts capped to the lease, tagged lease=<id>
    GET    /run-cloud/{platform}            list: only this lease's session
    any    /run-cloud/{platform}/{sid}/...  only the lease's session; never .../tags (a keep=true tag would dodge the reaper)
    DELETE /run-cloud/{platform}/{sid}      ends the lease too
    POST   /run-cloud/assets/uploads, POST /run-cloud/assets/{id}/finalize, GET /run-cloud/assets/{id}  (app upload)
    anything else                           403

CONTROLS: callers must be an allowed repository (ALLOWED_REPOSITORIES) with a GitHub OIDC token for AUDIENCE (fork pull
requests get none); a lease is at most MAX_LEASE_MINUTES at a time and MAX_TOTAL_MINUTES in all with renewals; at most
MAX_ACTIVE_PER_REPO and MAX_ACTIVE leases at once; at most DAILY_MINUTES leased per UTC day. Every request is logged
as one JSON line (lease, repo, run, actor, route, status), never a token or the key. The sweep ({"sweep": true}, every
minute) deletes the session of every lease past its expiry and ends the lease; run-cloud-reaper stays the backstop.

Standard library and boto3 only (the Lambda runtime). The JWT check is RS256 by hand: RSASSA-PKCS1-v1_5 over SHA-256.
"""
import base64
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

ISSUER = "https://token.actions.githubusercontent.com"
JWKS_URL = ISSUER + "/.well-known/jwks"
USER_AGENT = "run-cloud-broker/1"   # Cloudflare in front of api.run.cloud refuses Python-urllib's default
PLATFORMS = ("ios", "android")
# DigestInfo for SHA-256 (RFC 8017, 9.2 note 1).
SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")
LEASE_ID = re.compile(r"^[a-z0-9]{20}$")
SESSION_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
ASSET_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
SKEW = 60


def env_int(name, default):
    return int(os.environ.get(name, default))


CONFIG = {
    "api_url": os.environ.get("API_URL", "https://api.run.cloud").rstrip("/"),
    "audience": os.environ.get("AUDIENCE", "run-cloud-broker"),
    "repos": [r for r in os.environ.get("ALLOWED_REPOSITORIES", "").split(",") if r],
    "max_lease": env_int("MAX_LEASE_MINUTES", 30),
    "max_total": env_int("MAX_TOTAL_MINUTES", 55),
    "max_active_repo": env_int("MAX_ACTIVE_PER_REPO", 3),
    "max_active": env_int("MAX_ACTIVE", 6),
    "daily": env_int("DAILY_MINUTES", 600),
    "idle_cap_seconds": env_int("IDLE_CAP_SECONDS", 300),
    "table": os.environ.get("TABLE", "run-cloud-broker"),
    "secret_id": os.environ.get("SECRET_ID", "run-cloud/api-key"),
}


class HttpError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def b64url(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# ---------------------------------------------------------------- GitHub OIDC


_JWKS = {"keys": {}, "at": 0.0}


def urllib_get_json(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def jwks_key(kid, fetch=urllib_get_json, now=None):
    now = time.time() if now is None else now
    if kid not in _JWKS["keys"] and now - _JWKS["at"] > 30:
        data = fetch(JWKS_URL)
        _JWKS["keys"] = {k["kid"]: k for k in data.get("keys", []) if k.get("kty") == "RSA" and k.get("kid")}
        _JWKS["at"] = now
    key = _JWKS["keys"].get(kid)
    if not key:
        raise HttpError(401, "unknown signing key")
    return key


def rs256_valid(signing_input, signature, key):
    n = int.from_bytes(b64url(key["n"]), "big")
    e = int.from_bytes(b64url(key["e"]), "big")
    k = (n.bit_length() + 7) // 8
    s = int.from_bytes(signature, "big")
    if len(signature) != k or s >= n:
        return False
    em = pow(s, e, n).to_bytes(k, "big")
    digest = hashlib.sha256(signing_input).digest()
    pad = k - 3 - len(SHA256_PREFIX) - len(digest)
    if pad < 8:
        return False
    expected = b"\x00\x01" + b"\xff" * pad + b"\x00" + SHA256_PREFIX + digest
    return hmac.compare_digest(em, expected)


def verify_github_token(token, now=None, fetch=urllib_get_json):
    """The claims of a valid GitHub Actions OIDC token for this audience and an allowed repository, else HttpError."""
    now = time.time() if now is None else now
    try:
        h, p, s = token.split(".")
        header = json.loads(b64url(h))
        claims = json.loads(b64url(p))
        signature = b64url(s)
    except (ValueError, TypeError, json.JSONDecodeError):
        raise HttpError(401, "malformed token")
    if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
        raise HttpError(401, "unsupported token")
    if not rs256_valid((h + "." + p).encode(), signature, jwks_key(header["kid"], fetch, now)):
        raise HttpError(401, "bad signature")
    aud = claims.get("aud")
    auds = aud if isinstance(aud, list) else [aud]
    if claims.get("iss") != ISSUER or CONFIG["audience"] not in auds:
        raise HttpError(401, "wrong issuer or audience")
    exp, nbf = claims.get("exp"), claims.get("nbf", claims.get("iat", 0))
    if not isinstance(exp, (int, float)) or exp + SKEW < now or (isinstance(nbf, (int, float)) and nbf - SKEW > now):
        raise HttpError(401, "token expired or not yet valid")
    if claims.get("repository") not in CONFIG["repos"]:
        raise HttpError(403, "repository not allowed")
    return claims


# ---------------------------------------------------------------- state (DynamoDB)


class Store:
    """Leases and counters in one DynamoDB table (pk): lease#<id>, active#<repo>, active#*, day#<YYYY-MM-DD>."""

    def __init__(self, client, table):
        self.db, self.table = client, table

    def _cond_add(self, pk, attr, delta, limit):
        try:
            self.db.update_item(
                TableName=self.table, Key={"pk": {"S": pk}},
                UpdateExpression="ADD #a :d",
                ConditionExpression="attribute_not_exists(#a) OR #a <= :room",
                ExpressionAttributeNames={"#a": attr},
                ExpressionAttributeValues={":d": {"N": str(delta)}, ":room": {"N": str(limit - delta)}},
            )
            return True
        except self.db.exceptions.ConditionalCheckFailedException:
            return False

    def _add(self, pk, attr, delta):
        self.db.update_item(TableName=self.table, Key={"pk": {"S": pk}}, UpdateExpression="ADD #a :d",
                            ExpressionAttributeNames={"#a": attr}, ExpressionAttributeValues={":d": {"N": str(delta)}})

    def reserve(self, repo, minutes, day):
        """Take a slot for repo, a global slot and `minutes` of today's budget, all or nothing."""
        if not self._cond_add("day#" + day, "minutes", minutes, CONFIG["daily"]):
            raise HttpError(429, "today's lease budget is spent")
        if not self._cond_add("active#*", "n", 1, CONFIG["max_active"]):
            self._add("day#" + day, "minutes", -minutes)
            raise HttpError(429, "too many leases open")
        if not self._cond_add("active#" + repo, "n", 1, CONFIG["max_active_repo"]):
            self._add("active#*", "n", -1)
            self._add("day#" + day, "minutes", -minutes)
            raise HttpError(429, "too many leases open for this repository")

    def budget(self, minutes, day):
        if not self._cond_add("day#" + day, "minutes", minutes, CONFIG["daily"]):
            raise HttpError(429, "today's lease budget is spent")

    def put_lease(self, lease):
        self.db.put_item(TableName=self.table, Item=to_item(lease), ConditionExpression="attribute_not_exists(pk)")

    def get_lease(self, lease_id):
        item = self.db.get_item(TableName=self.table, Key={"pk": {"S": "lease#" + lease_id}}, ConsistentRead=True).get("Item")
        return from_item(item) if item else None

    def set_session(self, lease_id, session_id):
        try:
            self.db.update_item(
                TableName=self.table, Key={"pk": {"S": "lease#" + lease_id}},
                UpdateExpression="SET session_id = :s", ConditionExpression="attribute_not_exists(session_id) AND #st = :a",
                ExpressionAttributeNames={"#st": "state"}, ExpressionAttributeValues={":s": {"S": session_id}, ":a": {"S": "active"}},
            )
            return True
        except self.db.exceptions.ConditionalCheckFailedException:
            return False

    def extend(self, lease_id, expires_at):
        try:
            self.db.update_item(
                TableName=self.table, Key={"pk": {"S": "lease#" + lease_id}},
                UpdateExpression="SET expires_at = :e", ConditionExpression="#st = :a AND expires_at < :e",
                ExpressionAttributeNames={"#st": "state"},
                ExpressionAttributeValues={":e": {"N": str(expires_at)}, ":a": {"S": "active"}},
            )
            return True
        except self.db.exceptions.ConditionalCheckFailedException:
            return False

    def end(self, lease, reason, now):
        """Mark the lease ended (once) and give back its slots. True only for the call that ended it."""
        try:
            self.db.update_item(
                TableName=self.table, Key={"pk": {"S": "lease#" + lease["lease_id"]}},
                UpdateExpression="SET #st = :e, ended_at = :t, end_reason = :r",
                ConditionExpression="#st = :a", ExpressionAttributeNames={"#st": "state"},
                ExpressionAttributeValues={":e": {"S": "ended"}, ":a": {"S": "active"}, ":t": {"N": str(int(now))}, ":r": {"S": reason}},
            )
        except self.db.exceptions.ConditionalCheckFailedException:
            return False
        self._add("active#*", "n", -1)
        self._add("active#" + lease["repo"], "n", -1)
        return True

    def active_leases(self):
        out, kwargs = [], {
            "TableName": self.table, "FilterExpression": "begins_with(pk, :p) AND #st = :a",
            "ExpressionAttributeNames": {"#st": "state"},
            "ExpressionAttributeValues": {":p": {"S": "lease#"}, ":a": {"S": "active"}},
        }
        while True:
            page = self.db.scan(**kwargs)
            out += [from_item(i) for i in page.get("Items", [])]
            if "LastEvaluatedKey" not in page:
                return out
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


LEASE_FIELDS = {"lease_id": "S", "token_hash": "S", "repo": "S", "run_id": "S", "actor": "S", "ref": "S", "workflow": "S",
                "platform": "S", "state": "S", "session_id": "S", "created_at": "N", "expires_at": "N", "max_expires_at": "N",
                "minutes": "N", "ttl": "N"}


def to_item(lease):
    item = {"pk": {"S": "lease#" + lease["lease_id"]}}
    for k, t in LEASE_FIELDS.items():
        if lease.get(k) is not None:
            item[k] = {t: str(lease[k])}
    return item


def from_item(item):
    out = {}
    for k, v in item.items():
        if k == "pk":
            continue
        if "N" in v:
            out[k] = int(float(v["N"]))
        elif "S" in v:
            out[k] = v["S"]
    return out


# ---------------------------------------------------------------- run.cloud


def urllib_transport(method, url, headers, body, timeout):
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read()


class RunCloud:
    def __init__(self, key, transport=urllib_transport, base=None):
        self.key, self.transport, self.base = key, transport, base or CONFIG["api_url"]

    def call(self, method, path, body=None, headers=None, timeout=280):
        h = {"Authorization": "Bearer " + self.key, "User-Agent": USER_AGENT, "Accept": "application/json"}
        for name in ("content-type", "idempotency-key", "accept"):
            if headers and headers.get(name):
                h[name.title()] = headers[name]
        status, rheaders, rbody = self.transport(method, self.base + path, h, body, timeout)
        if self.key and rbody and self.key.encode() in rbody:
            rbody = rbody.replace(self.key.encode(), b"[redacted]")
        return status, rheaders, rbody

    def delete_session(self, platform, session_id):
        status, _, body = self.call("DELETE", "/run-cloud/%s/%s" % (platform, urllib.parse.quote(session_id, safe="")))
        if status not in (200, 202, 204, 404, 410):
            raise HttpError(502, "run.cloud delete answered %d" % status)
        return status


# ---------------------------------------------------------------- the API


def now_s():
    return time.time()


def lease_view(lease, token=None):
    out = {k: lease.get(k) for k in ("lease_id", "repo", "run_id", "platform", "state", "session_id", "minutes")}
    out["expires_at"] = iso(lease["expires_at"])
    out["max_expires_at"] = iso(lease["max_expires_at"])
    if token:
        out["token"] = token
    return out


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def minutes_arg(body, default):
    m = body.get("minutes", default)
    if not isinstance(m, int) or isinstance(m, bool) or m < 1:
        raise HttpError(400, "minutes must be a whole number, at least 1")
    return min(m, CONFIG["max_lease"])


def bearer(headers):
    auth = headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise HttpError(401, "missing bearer token")
    return auth[7:].strip()


def lease_from_token(store, token, now):
    """The active, unexpired lease a lease token (rcl_<id>.<secret>) belongs to."""
    m = re.match(r"^rcl_([a-z0-9]{20})\.([A-Za-z0-9_-]{20,})$", token or "")
    if not m:
        raise HttpError(401, "not a lease token")
    lease = store.get_lease(m.group(1))
    if not lease or not hmac.compare_digest(lease.get("token_hash", ""), hashlib.sha256(token.encode()).hexdigest()):
        raise HttpError(401, "unknown lease token")
    if lease["state"] != "active" or lease["expires_at"] <= now:
        raise HttpError(410, "lease ended or expired")
    return lease


def create_lease(store, claims, body, now):
    minutes = minutes_arg(body, 20)
    platform = body.get("platform", "ios")
    if platform not in PLATFORMS:
        raise HttpError(400, "platform must be one of %s" % ", ".join(PLATFORMS))
    repo = claims["repository"]
    store.reserve(repo, minutes, time.strftime("%Y-%m-%d", time.gmtime(now)))
    lease_id = "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(20))
    token = "rcl_%s.%s" % (lease_id, secrets.token_urlsafe(32))
    lease = {
        "lease_id": lease_id, "token_hash": hashlib.sha256(token.encode()).hexdigest(), "repo": repo,
        "run_id": str(claims.get("run_id", "")), "actor": str(claims.get("actor", "")), "ref": str(claims.get("ref", "")),
        "workflow": str(claims.get("workflow", ""))[:200], "platform": platform, "state": "active",
        "created_at": int(now), "expires_at": int(now + minutes * 60),
        "max_expires_at": int(now + CONFIG["max_total"] * 60), "minutes": minutes, "ttl": int(now + 7 * 86400),
    }
    store.put_lease(lease)
    return lease, token


def renew_lease(store, lease, body, now):
    minutes = minutes_arg(body, 10)
    new_exp = min(int(max(lease["expires_at"], now) + minutes * 60), lease["max_expires_at"])
    if new_exp <= lease["expires_at"]:
        raise HttpError(409, "lease is at its maximum length")
    added = math.ceil((new_exp - lease["expires_at"]) / 60)
    store.budget(added, time.strftime("%Y-%m-%d", time.gmtime(now)))
    if not store.extend(lease["lease_id"], new_exp):
        raise HttpError(409, "lease changed; try again")
    lease["expires_at"], lease["minutes"] = new_exp, lease["minutes"] + added
    return lease


def release(store, rc, lease, reason, now):
    if lease.get("session_id"):
        rc.delete_session(lease["platform"], lease["session_id"])
    store.end(lease, reason, now)


def duration_seconds(value):
    if value is None or value == "none":
        return None
    m = re.match(r"^(\d+)(ms|s|m|h)?$", str(value).strip())
    if not m:
        raise HttpError(400, "timeouts look like 90s, 2m or 1h")
    n, unit = int(m.group(1)), m.group(2) or "s"
    return {"ms": n / 1000, "s": n, "m": n * 60, "h": n * 3600}[unit]


def proxy(store, rc, lease, method, path, query, headers, body, now):
    """Forward one run.cloud call for this lease, or refuse it. Returns (status, headers, body, lease_ended)."""
    parts = path.strip("/").split("/")   # ["run-cloud", platform|assets, ...]
    qs = ("?" + query) if query else ""
    if len(parts) >= 2 and parts[1] == "assets":
        ok = (method == "POST" and parts[2:] == ["uploads"]) or \
             (method == "POST" and len(parts) == 4 and ASSET_ID.match(parts[2]) and parts[3] == "finalize") or \
             (method == "GET" and len(parts) == 3 and ASSET_ID.match(parts[2]))
        if not ok:
            raise HttpError(403, "not allowed through the broker")
        return rc.call(method, path + qs, body, headers) + (False,)
    if len(parts) < 2 or parts[1] != lease["platform"]:
        raise HttpError(403, "not allowed through the broker")
    if len(parts) == 2 and method == "POST":
        return create_session(store, rc, lease, path, headers, body, now) + (False,)
    if len(parts) == 2 and method == "GET":
        status, h, raw = rc.call("GET", path + qs, None, headers)
        if status != 200:
            return status, h, raw, False
        data = json.loads(raw or b"null")
        keep = lambda rows: [r for r in rows if isinstance(r, dict) and r.get("id") and r.get("id") == lease.get("session_id")]
        if isinstance(data, list):
            data = keep(data)
        elif isinstance(data, dict) and isinstance(data.get("sessions"), list):
            data = {k: v for k, v in data.items() if k not in ("cursor", "nextCursor")}
            data["sessions"] = keep(data["sessions"])
        else:
            data = []
        return 200, {"Content-Type": "application/json"}, json.dumps(data).encode(), False
    sid = urllib.parse.unquote(parts[2])
    if not lease.get("session_id") or sid != lease["session_id"]:
        raise HttpError(403, "not this lease's session")
    if len(parts) >= 4 and parts[3] == "tags":
        raise HttpError(403, "tags are set by the broker")
    status, h, raw = rc.call(method, path + qs, body, headers)
    ended = False
    if len(parts) == 3 and method == "DELETE" and status in (200, 202, 204, 404, 410):
        ended = store.end(lease, "deleted", now)
    return status, h, raw, ended


def create_session(store, rc, lease, path, headers, body, now):
    if lease.get("session_id"):
        raise HttpError(409, "this lease already has a session")
    try:
        req = json.loads(body or b"{}")
    except json.JSONDecodeError:
        raise HttpError(400, "create body must be JSON")
    if not isinstance(req, dict):
        raise HttpError(400, "create body must be a JSON object")
    idle = duration_seconds(req.get("inactivityTimeout"))
    req["inactivityTimeout"] = "%ds" % min(idle or CONFIG["idle_cap_seconds"], CONFIG["idle_cap_seconds"])
    left = max(60, lease["max_expires_at"] - int(now))
    hard = duration_seconds(req.get("hardTimeout"))
    req["hardTimeout"] = "%dm" % math.ceil(min(hard or left, left) / 60)
    tags = {k: v for k, v in (req.get("tags") or req.get("labels") or {}).items() if k != "keep"} if isinstance(req.get("tags") or req.get("labels") or {}, dict) else {}
    tags["lease"] = lease["lease_id"]
    req["tags"] = tags
    req.pop("labels", None)
    status, h, raw = rc.call("POST", path, json.dumps(req).encode(), {**headers, "content-type": "application/json"})
    if 200 <= status < 300:
        made = json.loads(raw or b"{}")
        sid = made.get("id") or (made.get("session") or {}).get("id")
        if not isinstance(sid, str) or not SESSION_ID.match(sid):
            raise HttpError(502, "run.cloud made no session id")
        if not store.set_session(lease["lease_id"], sid):
            rc.delete_session(lease["platform"], sid)
            raise HttpError(409, "this lease already has a session")
        lease["session_id"] = sid
    return status, h, raw


def sweep(store, rc, now, log):
    ended, errors = 0, []
    for lease in store.active_leases():
        if lease["expires_at"] > now:
            continue
        try:
            release(store, rc, lease, "expired", now)
            ended += 1
            log({"event": "sweep", "lease": lease["lease_id"], "repo": lease["repo"], "session": lease.get("session_id")})
        except Exception as exc:  # retried by the next sweep
            errors.append("%s: %s" % (lease["lease_id"], exc))
    if errors:
        raise RuntimeError("sweep failed for %d lease(s): %s" % (len(errors), "; ".join(errors)[:500]))
    return {"ended": ended}


# ---------------------------------------------------------------- Lambda glue


def respond(status, payload, headers=None):
    return {"statusCode": status, "headers": {"Content-Type": "application/json", **(headers or {})},
            "body": json.dumps(payload)}


def passthrough(status, headers, raw):
    ctype = next((v for k, v in (headers or {}).items() if k.lower() == "content-type"), "application/octet-stream")
    if ctype.startswith(("application/json", "text/")):
        return {"statusCode": status, "headers": {"Content-Type": ctype}, "body": raw.decode("utf-8", "replace")}
    return {"statusCode": status, "headers": {"Content-Type": ctype}, "body": base64.b64encode(raw or b"").decode(),
            "isBase64Encoded": True}


def log_line(record):
    print(json.dumps(record, sort_keys=True))


def handle_http(event, store, rc_factory, now, log=log_line, verify=verify_github_token):
    method = event.get("requestContext", {}).get("http", {}).get("method", "GET")
    path = event.get("rawPath", "/")
    query = event.get("rawQueryString", "")
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    raw = event.get("body") or ""
    body = base64.b64decode(raw) if event.get("isBase64Encoded") else raw.encode()
    record = {"method": method, "route": re.sub(r"/[A-Za-z0-9_.:-]{12,}", "/:id", path)}
    try:
        if path == "/v1/leases" and method == "POST":
            claims = verify(bearer(headers), now)
            record.update(repo=claims["repository"], run=str(claims.get("run_id", "")), actor=claims.get("actor"))
            lease, token = create_lease(store, claims, json.loads(body or b"{}"), now)
            record["lease"] = lease["lease_id"]
            return respond(201, lease_view(lease, token))
        m = re.match(r"^/v1/leases/([a-z0-9]{20})(/renew)?$", path)
        if m:
            lease = lease_from_token(store, bearer(headers), now)
            record.update(lease=lease["lease_id"], repo=lease["repo"], run=lease["run_id"])
            if lease["lease_id"] != m.group(1):
                raise HttpError(403, "not this lease")
            if m.group(2) and method == "POST":
                return respond(200, lease_view(renew_lease(store, lease, json.loads(body or b"{}"), now)))
            if not m.group(2) and method == "GET":
                return respond(200, lease_view(lease))
            if not m.group(2) and method == "DELETE":
                release(store, rc_factory(), lease, "cancelled", now)
                lease["state"] = "ended"
                return respond(200, lease_view(lease))
            raise HttpError(405, "method not allowed")
        if path.startswith("/run-cloud/"):
            lease = lease_from_token(store, bearer(headers), now)
            record.update(lease=lease["lease_id"], repo=lease["repo"], run=lease["run_id"])
            status, h, raw_out, _ = proxy(store, rc_factory(), lease, method, path, query, headers, body, now)
            record["upstream"] = status
            return passthrough(status, h, raw_out)
        raise HttpError(404, "no such route")
    except HttpError as exc:
        record["error"] = exc.message
        return respond(exc.status, {"error": exc.message})
    except json.JSONDecodeError:
        record["error"] = "bad JSON"
        return respond(400, {"error": "body must be JSON"})
    finally:
        log(record)


_KEY = {}


def run_cloud_key():
    if "key" not in _KEY:
        import boto3
        raw = boto3.client("secretsmanager").get_secret_value(SecretId=CONFIG["secret_id"])["SecretString"]
        try:
            _KEY["key"] = json.loads(raw)["RUN_CLOUD_API_KEY"]
        except (ValueError, KeyError, TypeError):
            _KEY["key"] = raw.strip()
    return _KEY["key"]


def lambda_handler(event, context):
    import boto3
    store = Store(boto3.client("dynamodb"), CONFIG["table"])
    rc_factory = lambda: RunCloud(run_cloud_key())
    now = now_s()
    if isinstance(event, dict) and (event.get("sweep") or event.get("source") == "aws.events"):
        result = sweep(store, rc_factory(), now, log_line)
        log_line({"event": "sweep-summary", **result})
        return result
    return handle_http(event, store, rc_factory, now)
