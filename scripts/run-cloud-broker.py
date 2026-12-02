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
    GET|DELETE /run-cloud/{platform}/{sid}            the lease's session; DELETE ends the lease too
    GET|POST|DELETE /run-cloud/{platform}/{sid}/a[/b[/c]]  its calls (tap, screenshot, logs, ...); never .../tags
    POST   /run-cloud/assets/uploads (the SDK's fields, a size and count cap; the asset becomes this lease's own),
    POST   /run-cloud/assets/{id}/finalize, GET /run-cloud/assets/{id}       only for this lease's own uploads
    anything else                           403
  Paths are checked segment by segment (letters, digits, - and _; no %, no dot segment, no empty segment) and rebuilt
  before they are forwarded, so nothing a caller writes can reach another run.cloud route. PUT and PATCH are never
  forwarded. A create keeps only the documented session fields (no orgId), and its tags never include keep.

CONTROLS: callers must be an allowed repository (ALLOWED_REPOSITORIES, name:repository_id:owner_id, so a deleted and
re-created repository of the same name is refused) with a GitHub OIDC token for AUDIENCE (fork pull requests get none;
pull_request_target, which runs with the base repository's token on a fork's event, is refused); a lease is at most
MAX_LEASE_MINUTES at a time and MAX_TOTAL_MINUTES in all with renewals; at most MAX_ACTIVE_PER_REPO and MAX_ACTIVE
leases at once; at most DAILY_MINUTES leased per UTC day. Every request is logged as one JSON line (lease, repo, run,
actor, route, status), never a token or the key. The sweep ({"sweep": true}, every minute) deletes the session of
every lease past its expiry and ends the lease; run-cloud-reaper stays the backstop. A lease and the counters it moves
change in one DynamoDB transaction, so they cannot drift apart. A session whose create was sent but never recorded
(the function stopped mid-create) is found by its lease tag and deleted with the lease. Unused minutes go back to the
day's budget when a lease ends early.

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
SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")      # a sub-resource or asset id: no dot, no %, never empty
QUERY_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,39}$")
QUERY_KEYS_DROPPED = {"orgid", "all", "tag"}                     # another org, every session, another lease's tag
MAX_SUBPATH = 3
# CreateSessionOptions in @run-cloud/sdk 0.78, plus autoDelete (the runcloud CLI's --rm): what a session create may
# carry. Left out on purpose: orgId (another org), devHost (a host outside run.cloud's fleet) and restoreState (a saved
# state of anyone's in the org, app data included). installAssets and placementAssetId must be this lease's uploads;
# idempotencyKey is prefixed with the lease id, so one lease cannot replay another's create and receive its session.
CREATE_FIELDS = {"platformName", "runcloud:options", "model", "region", "displayName", "tags", "labels",
                 "installAssets", "placementAssetId", "zone", "inactivityTimeout", "hardTimeout", "codec",
                 "needsHostClipboard", "idempotencyKey", "autoDelete"}
# RunCloudIosOptions as the runcloud CLI sends them.
IOS_OPTIONS = {"capabilities", "platformVersion", "deviceName"}
# AssetCreateUploadOptions, without orgId.
UPLOAD_FIELDS = {"filename", "byteSize", "md5", "contentType", "name", "uploadBatchId", "uploadRunId", "partNumber"}
MIN_IDLE_SECONDS = 30
SKEW = 60


def env_int(name, default):
    return int(os.environ.get(name, default))


CONFIG = {
    "api_url": os.environ.get("API_URL", "https://api.run.cloud").rstrip("/"),
    "audience": os.environ.get("AUDIENCE", "run-cloud-broker"),
    # name:repository_id:repository_owner_id, comma separated
    "repos": {r.split(":")[0]: tuple(r.split(":")[1:3]) for r in os.environ.get("ALLOWED_REPOSITORIES", "").split(",")
              if r.count(":") == 2},
    "max_lease": env_int("MAX_LEASE_MINUTES", 30),
    "max_total": env_int("MAX_TOTAL_MINUTES", 55),
    "max_active_repo": env_int("MAX_ACTIVE_PER_REPO", 3),
    "max_active": env_int("MAX_ACTIVE", 6),
    "daily": env_int("DAILY_MINUTES", 600),
    "idle_cap_seconds": env_int("IDLE_CAP_SECONDS", 300),
    "max_uploads": env_int("MAX_UPLOADS_PER_LEASE", 4),
    "max_upload_bytes": env_int("MAX_UPLOAD_BYTES", 2 * 1024 ** 3),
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
        _JWKS["at"] = now                       # a failing fetch is not retried on every request either
        try:
            data = fetch(JWKS_URL)
        except Exception:
            raise HttpError(503, "could not read GitHub's signing keys")
        if not isinstance(data, dict) or not isinstance(data.get("keys"), list):
            raise HttpError(503, "could not read GitHub's signing keys")
        _JWKS["keys"] = {k["kid"]: k for k in data["keys"]
                         if isinstance(k, dict) and k.get("kty") == "RSA" and isinstance(k.get("kid"), str)
                         and isinstance(k.get("n"), str) and isinstance(k.get("e"), str)}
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
    except (ValueError, TypeError, json.JSONDecodeError, AttributeError):
        raise HttpError(401, "malformed token")
    if not isinstance(header, dict) or not isinstance(claims, dict):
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
    pinned = CONFIG["repos"].get(claims.get("repository"))
    if not pinned or (str(claims.get("repository_id")), str(claims.get("repository_owner_id"))) != pinned:
        raise HttpError(403, "repository not allowed")
    if claims.get("event_name") == "pull_request_target":
        raise HttpError(403, "pull_request_target runs are not allowed")
    return claims


# ---------------------------------------------------------------- state (DynamoDB)


class Store:
    """Leases and counters in one DynamoDB table (pk): lease#<id>, active#<repo>, active#*, day#<YYYY-MM-DD>.
    A lease and the counters it moves change in one transaction, so the counters cannot drift from the leases."""

    def __init__(self, client, table):
        self.db, self.table = client, table

    def _key(self, pk):
        return {"pk": {"S": pk}}

    def _counter(self, pk, attr, delta, limit=None):
        u = {"TableName": self.table, "Key": self._key(pk), "UpdateExpression": "ADD #a :d",
             "ExpressionAttributeNames": {"#a": attr}, "ExpressionAttributeValues": {":d": {"N": str(delta)}}}
        if limit is not None:
            u["ConditionExpression"] = "attribute_not_exists(#a) OR #a <= :room"
            u["ExpressionAttributeValues"][":room"] = {"N": str(limit - delta)}
        return {"Update": u}

    def _transact(self, items, refusals, attempts=4):
        """Write every item or none; on a failed condition, HttpError for the first item that failed. A cancellation for
        any other reason (another transaction on the same counter) is retried."""
        for attempt in range(attempts):
            try:
                self.db.transact_write_items(TransactItems=items)
                return
            except self.db.exceptions.TransactionCanceledException as exc:
                reasons = getattr(exc, "response", {}).get("CancellationReasons") or []
                for i, r in enumerate(reasons):
                    if r.get("Code") == "ConditionalCheckFailed" and i < len(refusals) and refusals[i]:
                        raise refusals[i]
                if attempt + 1 < attempts:
                    time.sleep(0.05 * (2 ** attempt) + secrets.randbelow(50) / 1000)
        raise HttpError(409, "busy; try again")

    def open_lease(self, lease, day):
        """Take today's minutes, a global slot and a repository slot, and store the lease: all or nothing."""
        if lease["minutes"] > CONFIG["daily"]:     # a day's first charge is not checked by the counter's condition
            raise HttpError(429, "today's lease budget is spent")
        self._transact([
            self._counter("day#" + day, "minutes", lease["minutes"], CONFIG["daily"]),
            self._counter("active#*", "n", 1, CONFIG["max_active"]),
            self._counter("active#" + lease["repo"], "n", 1, CONFIG["max_active_repo"]),
            {"Put": {"TableName": self.table, "Item": to_item(lease), "ConditionExpression": "attribute_not_exists(pk)"}},
        ], [HttpError(429, "today's lease budget is spent"), HttpError(429, "too many leases open"),
            HttpError(429, "too many leases open for this repository"), HttpError(409, "lease id taken; try again")])

    def extend(self, lease, expires_at, day, added):
        """Move the expiry and charge `added` minutes to `day`, which the lease remembers for a refund."""
        charged = lease.get("charged_minutes", 0) + added if lease.get("charged_day") == day else added
        if added > CONFIG["daily"]:
            raise HttpError(429, "today's lease budget is spent")
        self._transact([
            self._counter("day#" + day, "minutes", added, CONFIG["daily"]),
            {"Update": {"TableName": self.table, "Key": self._key("lease#" + lease["lease_id"]),
                        "UpdateExpression": "SET #ex = :e, #cd = :d, #cm = :c, #mi = :m",
                        "ConditionExpression": "#st = :a AND #ex = :old",
                        "ExpressionAttributeNames": {"#st": "state", "#ex": "expires_at", "#cd": "charged_day",
                                                     "#cm": "charged_minutes", "#mi": "minutes"},
                        "ExpressionAttributeValues": {":e": {"N": str(expires_at)}, ":a": {"S": "active"}, ":d": {"S": day},
                                                      ":old": {"N": str(lease["expires_at"])},
                                                      ":c": {"N": str(charged)}, ":m": {"N": str(lease["minutes"] + added)}}}},
        ], [HttpError(429, "today's lease budget is spent"), HttpError(409, "lease changed; try again")])
        lease.update(expires_at=expires_at, charged_day=day, charged_minutes=charged, minutes=lease["minutes"] + added)

    def end(self, lease, reason, now):
        """Mark the lease ended, give back its slots and its unused minutes. True only for the call that ended it."""
        items = [
            {"Update": {"TableName": self.table, "Key": self._key("lease#" + lease["lease_id"]),
                        "UpdateExpression": "SET #st = :e, #ea = :t, #er = :r, #tt = :ttl",
                        "ConditionExpression": "#st = :a OR #st = :g",
                        "ExpressionAttributeNames": {"#st": "state", "#ea": "ended_at", "#er": "end_reason", "#tt": "ttl"},
                        # Only an ended lease expires from the table: an active one holds counter slots.
                        "ExpressionAttributeValues": {":e": {"S": "ended"}, ":a": {"S": "active"}, ":g": {"S": "ending"},
                                                      ":t": {"N": str(int(now))}, ":r": {"S": reason},
                                                      ":ttl": {"N": str(int(now + 7 * 86400))}}}},
            self._counter("active#*", "n", -1),
            self._counter("active#" + lease["repo"], "n", -1),
        ]
        unused = min(max(0, (lease["expires_at"] - int(now)) // 60), lease.get("charged_minutes", 0))
        if unused and lease.get("charged_day"):
            items.append(self._counter("day#" + lease["charged_day"], "minutes", -unused))
        try:
            self._transact(items, [HttpError(410, "ended")] + [None] * (len(items) - 1))
        except HttpError as exc:
            if exc.status == 410:
                return False
            raise
        return True

    def claim(self, lease, now, expired_only=False):
        """Mark the lease `ending` before anything is deleted upstream, so a renewal that has not committed yet fails
        instead of extending a lease whose simulator is being deleted. An `ending` lease (its cleanup failed) can be
        claimed again. True when this call may clean it up."""
        cond = "#st = :a AND #ex <= :now OR #st = :g" if expired_only else "#st = :a OR #st = :g"
        try:
            out = self.db.update_item(
                TableName=self.table, Key=self._key("lease#" + lease["lease_id"]), UpdateExpression="SET #st = :g",
                ConditionExpression=cond, ReturnValues="ALL_NEW",
                ExpressionAttributeNames={"#st": "state", "#ex": "expires_at"} if expired_only else {"#st": "state"},
                ExpressionAttributeValues={":a": {"S": "active"}, ":g": {"S": "ending"},
                                           **({":now": {"N": str(int(now))}} if expired_only else {})})
        except self.db.exceptions.ConditionalCheckFailedException:
            return False
        # The row as claimed: a renewal that committed after this lease was read moved its expiry and charge, and the
        # refund, the session and the uploads must be the ones that are really there.
        lease.update(from_item((out or {}).get("Attributes") or {}))
        lease["state"] = "ending"
        return True

    def get_lease(self, lease_id):
        item = self.db.get_item(TableName=self.table, Key=self._key("lease#" + lease_id), ConsistentRead=True).get("Item")
        return from_item(item) if item else None

    def _try(self, **kwargs):
        try:
            self.db.update_item(TableName=self.table, **kwargs)
            return True
        except self.db.exceptions.ConditionalCheckFailedException:
            return False

    def mark_creating(self, lease_id, now):
        """Claim the lease's one create before it is sent. `tagged` stays set for good: from then on the lease's end also
        deletes every session run.cloud has tagged with the lease, whatever was recorded."""
        return self._try(
            Key=self._key("lease#" + lease_id), UpdateExpression="SET #cr = :t, #tg = :t",
            ConditionExpression="attribute_not_exists(#si) AND attribute_not_exists(#cr) AND #st = :a",
            ExpressionAttributeNames={"#st": "state", "#cr": "creating", "#tg": "tagged", "#si": "session_id"}, ExpressionAttributeValues={":t": {"N": str(int(now))}, ":a": {"S": "active"}})

    def clear_creating(self, lease_id):
        """run.cloud refused the create: nothing was made, so the lease may try again."""
        self.db.update_item(TableName=self.table, Key=self._key("lease#" + lease_id), UpdateExpression="REMOVE #cr",
                            ExpressionAttributeNames={"#cr": "creating"})

    def reserve_upload(self, lease_id):
        return self._try(
            Key=self._key("lease#" + lease_id), UpdateExpression="ADD #up :one",
            ConditionExpression="(attribute_not_exists(#up) OR #up < :max) AND #st = :a",
            ExpressionAttributeNames={"#st": "state", "#up": "uploads"},
            ExpressionAttributeValues={":one": {"N": "1"}, ":max": {"N": str(CONFIG["max_uploads"])}, ":a": {"S": "active"}})

    def add_asset(self, lease_id, asset_id):
        """Record an upload on the lease, only while it is active: False when it ended during the upload."""
        return self._try(
            Key=self._key("lease#" + lease_id), UpdateExpression="ADD #as :s", ConditionExpression="#st = :a",
            ExpressionAttributeNames={"#as": "assets", "#st": "state"},
            ExpressionAttributeValues={":s": {"SS": [asset_id]}, ":a": {"S": "active"}})

    def refund_upload(self, lease_id):
        self.db.update_item(TableName=self.table, Key=self._key("lease#" + lease_id), UpdateExpression="ADD #up :d",
                            ExpressionAttributeNames={"#up": "uploads"}, ExpressionAttributeValues={":d": {"N": "-1"}})

    def set_session(self, lease_id, session_id):
        return self._try(
            Key=self._key("lease#" + lease_id), UpdateExpression="SET #si = :s",
            ConditionExpression="attribute_not_exists(#si) AND #st = :a",
            ExpressionAttributeNames={"#st": "state", "#si": "session_id"}, ExpressionAttributeValues={":s": {"S": session_id}, ":a": {"S": "active"}})

    def active_leases(self):
        out, kwargs = [], {
            "TableName": self.table, "FilterExpression": "begins_with(pk, :p) AND (#st = :a OR #st = :g)",
            "ExpressionAttributeNames": {"#st": "state"},
            "ExpressionAttributeValues": {":p": {"S": "lease#"}, ":a": {"S": "active"}, ":g": {"S": "ending"}},
        }
        while True:
            page = self.db.scan(**kwargs)
            out += [from_item(i) for i in page.get("Items", [])]
            if "LastEvaluatedKey" not in page:
                return out
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


LEASE_FIELDS = {"lease_id": "S", "token_hash": "S", "repo": "S", "run_id": "S", "actor": "S", "ref": "S", "workflow": "S",
                "platform": "S", "state": "S", "session_id": "S", "created_at": "N", "expires_at": "N", "max_expires_at": "N",
                "minutes": "N", "ttl": "N", "creating": "N", "tagged": "N", "charged_day": "S", "charged_minutes": "N",
                "uploads": "N"}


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
        elif "SS" in v:
            out[k] = set(v["SS"])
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

    def delete_asset(self, asset_id):
        status, _, _ = self.call("DELETE", "/run-cloud/assets/%s" % urllib.parse.quote(asset_id, safe=""))
        if status not in (200, 202, 204, 404, 410):
            raise HttpError(502, "run.cloud asset delete answered %d" % status)
        return status

    def tagged_sessions(self, platform, lease_id):
        """The ids of the sessions run.cloud has tagged lease=<lease_id> (the SDK's list filter)."""
        query = urllib.parse.urlencode({"tag": "lease:" + lease_id})
        status, _, body = self.call("GET", "/run-cloud/%s?%s" % (platform, query))
        if status != 200:
            raise HttpError(502, "run.cloud list answered %d" % status)
        data = json.loads(body or b"null")
        rows = data if isinstance(data, list) else (data.get("sessions") if isinstance(data, dict) else None)
        if not isinstance(rows, list):
            raise HttpError(502, "run.cloud list answered something else")
        return [r["id"] for r in rows if isinstance(r, dict) and isinstance(r.get("id"), str)
                and isinstance(r.get("tags"), dict) and r["tags"].get("lease") == lease_id]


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
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    lease_id = "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(20))
    token = "rcl_%s.%s" % (lease_id, secrets.token_urlsafe(32))
    lease = {
        "lease_id": lease_id, "token_hash": hashlib.sha256(token.encode()).hexdigest(), "repo": repo,
        "run_id": str(claims.get("run_id", "")), "actor": str(claims.get("actor", "")), "ref": str(claims.get("ref", "")),
        "workflow": str(claims.get("workflow", ""))[:200], "platform": platform, "state": "active",
        "created_at": int(now), "expires_at": int(now + min(minutes, CONFIG["max_total"]) * 60),
        "max_expires_at": int(now + CONFIG["max_total"] * 60), "minutes": minutes,
        "charged_day": day, "charged_minutes": minutes,
    }
    store.open_lease(lease, day)
    return lease, token


def renew_lease(store, lease, body, now):
    minutes = minutes_arg(body, 10)
    new_exp = min(int(max(lease["expires_at"], now) + minutes * 60), lease["max_expires_at"])
    if new_exp <= lease["expires_at"]:
        raise HttpError(409, "lease is at its maximum length")
    added = math.ceil((new_exp - lease["expires_at"]) / 60)
    store.extend(lease, new_exp, time.strftime("%Y-%m-%d", time.gmtime(now)), added)
    return lease


def clean_upstream(rc, lease, already_gone=()):
    """Delete everything of the lease's at run.cloud: its session, any session tagged with it, its uploads."""
    done = set(already_gone)
    if lease.get("session_id") and lease["session_id"] not in done:
        rc.delete_session(lease["platform"], lease["session_id"])
        done.add(lease["session_id"])
    if lease.get("tagged") or lease.get("creating"):
        for sid in rc.tagged_sessions(lease["platform"], lease["lease_id"]):
            if sid not in done:
                rc.delete_session(lease["platform"], sid)
    for aid in sorted(lease.get("assets", ())):     # the uploads go with the lease: nothing of it outlives it
        rc.delete_asset(aid)


def release(store, rc, lease, reason, now, expired_only=False):
    """Claim the lease, delete what it has at run.cloud, then end it. A failure leaves it `ending`, and the sweep
    tries again. False when another call (a renewal, another sweep) got there first."""
    if not store.claim(lease, now, expired_only):
        return False
    clean_upstream(rc, lease)
    return store.end(lease, reason, now)


def duration_seconds(value):
    if value is None or value == "none":
        return None
    m = re.match(r"^(\d{1,9})(ms|s|m|h)?$", str(value).strip())
    if not m:
        raise HttpError(400, "timeouts look like 90s, 2m or 1h")
    n, unit = int(m.group(1)), m.group(2) or "s"
    return {"ms": n / 1000, "s": n, "m": n * 60, "h": n * 3600}[unit]


def split_path(path):
    """The segments after /run-cloud/, or HttpError: no %, no backslash, no empty or dot segment anywhere."""
    if "%" in path or "\\" in path or not path.startswith("/run-cloud/"):
        raise HttpError(400, "malformed path")
    parts = path[len("/run-cloud/"):].split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise HttpError(400, "malformed path")
    return parts


def clean_query(query, drop_all=False):
    """The caller's query string re-encoded, without the keys that would widen a call past this lease."""
    if drop_all or not query:
        return ""
    pairs = []
    for k, v in urllib.parse.parse_qsl(query, keep_blank_values=True, strict_parsing=False):
        if not QUERY_KEY.match(k):
            raise HttpError(400, "malformed query")
        if k.lower() not in QUERY_KEYS_DROPPED:
            pairs.append((k, v))
    return ("?" + urllib.parse.urlencode(pairs)) if pairs else ""


def proxy(store, rc, lease, method, path, query, headers, body, now):
    """Forward one run.cloud call for this lease, or refuse it. Returns (status, headers, body, lease_ended).
    The upstream path is rebuilt from checked segments, never passed through."""
    parts = split_path(path)               # [platform|assets, ...]
    if method not in ("GET", "POST", "DELETE"):
        raise HttpError(403, "not allowed through the broker")
    headers = scoped_headers(headers, lease)
    if parts[0] == "assets":
        if method == "POST" and parts[1:] == ["uploads"]:
            return upload_asset(store, rc, lease, body, headers) + (False,)
        own = len(parts) >= 2 and parts[1] in lease.get("assets", set())
        ok = own and ((method == "POST" and len(parts) == 3 and parts[2] == "finalize") or
                      (method in ("GET", "DELETE") and len(parts) == 2))
        if not ok:
            raise HttpError(403, "only this lease's own uploads")
        return rc.call(method, "/run-cloud/" + "/".join(parts) + clean_query(query), body, headers) + (False,)
    if parts[0] != lease["platform"]:
        raise HttpError(403, "not allowed through the broker")
    base = "/run-cloud/" + lease["platform"]
    if len(parts) == 1 and method == "POST":
        return create_session(store, rc, lease, base, headers, body, now) + (False,)
    if len(parts) == 1 and method == "GET":
        status, h, raw = rc.call("GET", base + "?" + urllib.parse.urlencode({"tag": "lease:" + lease["lease_id"]}),
                                 None, headers)
        if status != 200:
            return status, h, raw, False
        try:
            data = json.loads(raw or b"null")
        except json.JSONDecodeError:
            raise HttpError(502, "run.cloud list answered something other than JSON")
        mine = lambda r: isinstance(r, dict) and isinstance(r.get("id"), str) and (
            r["id"] == lease.get("session_id") or (isinstance(r.get("tags"), dict) and r["tags"].get("lease") == lease["lease_id"]))
        if isinstance(data, list):
            data = [r for r in data if mine(r)]
        elif isinstance(data, dict) and isinstance(data.get("sessions"), list):
            data = {k: v for k, v in data.items() if k not in ("cursor", "nextCursor")}
            data["sessions"] = [r for r in data["sessions"] if mine(r)]
        else:
            data = []
        return 200, {"Content-Type": "application/json"}, json.dumps(data).encode(), False
    if len(parts) < 2 or not lease.get("session_id") or parts[1] != lease["session_id"]:
        raise HttpError(403, "not this lease's session")
    rest = parts[2:]
    if len(rest) > MAX_SUBPATH or not all(SEGMENT.match(p) for p in rest):
        raise HttpError(403, "not allowed through the broker")
    if any(p.lower() == "tags" for p in rest):
        raise HttpError(403, "tags are set by the broker")
    if not rest and method == "POST":
        raise HttpError(403, "not allowed through the broker")
    if rest and method == "POST":
        check_asset_refs(body, lease)
    upstream = base + "/" + urllib.parse.quote(lease["session_id"], safe="") + "".join("/" + p for p in rest)
    # The bare session path takes no query: DELETE ?saveState=1 would save the simulator's apps and data as a state that
    # outlives the lease and that nothing here can delete.
    status, h, raw = rc.call(method, upstream + clean_query(query, drop_all=not rest), body, headers)
    ended = False
    if not rest and method == "DELETE" and status in (200, 202, 204, 404, 410) and store.claim(lease, now):
        clean_upstream(rc, lease, already_gone={lease["session_id"]})   # tagged sessions and uploads go too
        ended = store.end(lease, "deleted", now)
    return status, h, raw, ended


def scoped_key(lease, key):
    """An idempotency key scoped to the lease (one lease cannot replay another's call), 53 characters whatever its length."""
    return "%s:%s" % (lease["lease_id"], hashlib.sha256(str(key).encode()).hexdigest()[:32])


def scoped_headers(headers, lease):
    out = dict(headers)
    if out.get("idempotency-key"):
        out["idempotency-key"] = scoped_key(lease, out["idempotency-key"])
    return out


def check_asset_refs(body, lease):
    """A session call that names assets (install, camera-video, microphone-audio, gallery) may name only this lease's
    own uploads: every key with "asset" in its name, at any depth, holding an id or a list of ids."""
    if not body:
        return
    try:
        data = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return                                   # not JSON: names no asset run.cloud could resolve
    mine = lease.get("assets", set())

    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if "asset" in str(k).lower():
                    ids = v if isinstance(v, list) else [v]
                    if not all(isinstance(i, str) and i in mine for i in ids):
                        raise HttpError(403, "only this lease's own uploads")
                else:
                    walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(data)


def upload_asset(store, rc, lease, body, headers):
    """Start an asset upload for this lease: SDK fields only, a size cap, a count cap; the asset joins the lease's own."""
    try:
        req = json.loads(body or b"{}")
    except json.JSONDecodeError:
        raise HttpError(400, "upload body must be JSON")
    if not isinstance(req, dict):
        raise HttpError(400, "upload body must be a JSON object")
    unknown = sorted(k for k in req if k not in UPLOAD_FIELDS)
    if unknown:
        raise HttpError(400, "not an upload field: %s" % ", ".join(unknown)[:200])
    size = req.get("byteSize")
    if not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= CONFIG["max_upload_bytes"]:
        raise HttpError(400, "byteSize must be a whole number of bytes, at most %d" % CONFIG["max_upload_bytes"])
    if not store.reserve_upload(lease["lease_id"]):
        raise HttpError(429, "this lease has made its %d uploads" % CONFIG["max_uploads"])
    # A call that raises may still have made the asset upstream, so its slot stays spent; a refusal gives it back.
    status, h, raw = rc.call("POST", "/run-cloud/assets/uploads", json.dumps(req).encode(),
                             {**headers, "content-type": "application/json"})
    if not 200 <= status < 300:
        store.refund_upload(lease["lease_id"])
    else:
        try:
            made = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            made = {}
        asset = made.get("asset") if isinstance(made, dict) else None
        aid = asset.get("id") if isinstance(asset, dict) else None
        if not isinstance(aid, str) or not SEGMENT.match(aid):
            raise HttpError(502, "run.cloud made no asset id")
        if not store.add_asset(lease["lease_id"], aid):   # the lease ended while uploading: nothing may outlive it
            rc.delete_asset(aid)
            raise HttpError(410, "lease ended or expired")
    return status, h, raw


def create_session(store, rc, lease, base, headers, body, now):
    if lease.get("session_id"):
        raise HttpError(409, "this lease already has a session")
    try:
        req = json.loads(body or b"{}")
    except json.JSONDecodeError:
        raise HttpError(400, "create body must be JSON")
    if not isinstance(req, dict):
        raise HttpError(400, "create body must be a JSON object")
    unknown = sorted(k for k in req if k not in CREATE_FIELDS)
    if unknown:
        raise HttpError(400, "not a session create field: %s" % ", ".join(unknown)[:200])
    mine = lease.get("assets", set())
    wanted = req.get("installAssets") or []
    placement = req.get("placementAssetId")
    if not isinstance(wanted, list) or not all(isinstance(a, str) and a in mine for a in wanted) or \
            ("placementAssetId" in req and not (isinstance(placement, str) and placement in mine)):
        raise HttpError(403, "installAssets and placementAssetId must be this lease's own uploads")
    if "idempotencyKey" in req:
        req["idempotencyKey"] = scoped_key(lease, req["idempotencyKey"])
    ios = req.get("runcloud:options")
    if ios is not None and (not isinstance(ios, dict) or set(ios) - IOS_OPTIONS):
        raise HttpError(400, "runcloud:options takes only %s" % ", ".join(sorted(IOS_OPTIONS)))
    idle = duration_seconds(req.get("inactivityTimeout"))
    req["inactivityTimeout"] = "%ds" % max(MIN_IDLE_SECONDS, min(idle or CONFIG["idle_cap_seconds"], CONFIG["idle_cap_seconds"]))
    left = max(60, lease["max_expires_at"] - int(now))
    hard = duration_seconds(req.get("hardTimeout"))
    req["hardTimeout"] = "%dm" % max(1, math.ceil(min(hard or left, left) / 60))
    given = req.pop("tags", None) or req.pop("labels", None) or {}
    req.pop("labels", None)
    if not isinstance(given, dict):
        raise HttpError(400, "tags must be an object")
    tags = {str(k): str(v) for k, v in given.items() if str(k).lower() not in ("keep", "lease")}
    tags["lease"] = lease["lease_id"]
    req["tags"] = tags
    if not store.mark_creating(lease["lease_id"], now):
        raise HttpError(409, "this lease already has a session")
    lease["creating"] = int(now)
    status, h, raw = rc.call("POST", base, json.dumps(req).encode(), {**headers, "content-type": "application/json"})
    if not 200 <= status < 300:
        if status >= 500:      # a gateway error can still have made one: delete what carries the lease's tag first
            for sid in rc.tagged_sessions(lease["platform"], lease["lease_id"]):
                rc.delete_session(lease["platform"], sid)
        store.clear_creating(lease["lease_id"])
        return status, h, raw
    try:
        made = json.loads(raw or b"{}")
    except json.JSONDecodeError:
        made = {}
    session = (made.get("session") if isinstance(made.get("session"), dict) else made) if isinstance(made, dict) else {}
    sid = session.get("id")
    if not isinstance(sid, str) or not SESSION_ID.match(sid):
        raise HttpError(502, "run.cloud made no session id")   # left marked creating: the lease's end deletes it by tag
    tags = session.get("tags")
    if not isinstance(tags, dict) or tags.get("lease") != lease["lease_id"]:
        # Not the session this create asked for (an idempotent replay of someone else's): never record or touch it.
        raise HttpError(409, "run.cloud answered with a session that is not this lease's")
    if not store.set_session(lease["lease_id"], sid):
        rc.delete_session(lease["platform"], sid)
        raise HttpError(409, "this lease ended while its session was being made")
    lease["session_id"] = sid
    return status, h, raw


def sweep(store, rc, now, log):
    ended, errors = 0, []
    for lease in store.active_leases():
        if lease["expires_at"] > now and lease["state"] != "ending":
            continue
        try:
            if release(store, rc, lease, "expired", now, expired_only=True):
                ended += 1
            log({"event": "sweep", "lease": lease["lease_id"], "repo": lease["repo"], "session": lease.get("session_id")})
        except Exception as exc:  # retried by the next sweep
            errors.append("%s: %s" % (lease["lease_id"], type(exc).__name__))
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


def json_object(body):
    data = json.loads(body or b"{}")
    if not isinstance(data, dict):
        raise HttpError(400, "body must be a JSON object")
    return data


def handle_http(event, store, rc_factory, now, log=log_line, verify=verify_github_token):
    record = {}
    try:
        out = route(event, store, rc_factory, now, verify, record)
        record["status"] = out["statusCode"]
        return out
    finally:
        log(record)


def route(event, store, rc_factory, now, verify, record):
    method = event.get("requestContext", {}).get("http", {}).get("method", "GET")
    path = event.get("rawPath", "/")
    query = event.get("rawQueryString", "")
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    raw = event.get("body") or ""
    body = base64.b64decode(raw) if event.get("isBase64Encoded") else raw.encode()
    record.update(method=method, route=re.sub(r"/[A-Za-z0-9_.:-]{12,}", "/:id", path))
    try:
        if path == "/v1/leases" and method == "POST":
            claims = verify(bearer(headers), now)
            record.update(repo=claims["repository"], run=str(claims.get("run_id", "")), actor=claims.get("actor"))
            lease, token = create_lease(store, claims, json_object(body), now)
            record["lease"] = lease["lease_id"]
            return respond(201, lease_view(lease, token))
        m = re.match(r"^/v1/leases/([a-z0-9]{20})(/renew)?$", path)
        if m:
            lease = lease_from_token(store, bearer(headers), now)
            record.update(lease=lease["lease_id"], repo=lease["repo"], run=lease["run_id"])
            if lease["lease_id"] != m.group(1):
                raise HttpError(403, "not this lease")
            if m.group(2) and method == "POST":
                return respond(200, lease_view(renew_lease(store, lease, json_object(body), now)))
            if not m.group(2) and method == "GET":
                return respond(200, lease_view(lease))
            if not m.group(2) and method == "DELETE":
                if not release(store, rc_factory(), lease, "cancelled", now):
                    raise HttpError(410, "lease ended or expired")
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
    except Exception as exc:   # never a traceback or upstream text to the caller; the type is in the log
        record["error"] = "internal: " + type(exc).__name__
        return respond(500, {"error": "internal error"})


_KEY = {}


KEY_TTL_SECONDS = 300      # a rotated key reaches a warm function within five minutes


def run_cloud_key():
    if "key" not in _KEY or time.time() - _KEY.get("at", 0) > KEY_TTL_SECONDS:
        _KEY["at"] = time.time()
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
        result = sweep(store, rc_factory(), now, log_line)   # its sweep-summary line feeds the not-sweeping alarm
        log_line({"event": "sweep-summary", **result})
        return result
    return handle_http(event, store, rc_factory, now)
