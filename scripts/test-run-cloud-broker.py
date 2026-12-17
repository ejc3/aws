#!/usr/bin/env python3
"""Tests for scripts/run-cloud-broker.py and run-cloud-broker.tf: no network, no AWS. A fake DynamoDB, a fake run.cloud
and a real RSA key (made here with pow arithmetic) stand in for the world."""
import base64
import hashlib
import importlib.util
import json
import random
import re
import unittest
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("broker", ROOT / "scripts" / "run-cloud-broker.py")
B = importlib.util.module_from_spec(spec)
spec.loader.exec_module(B)
TF = (ROOT / "run-cloud-broker.tf").read_text()
SECRETS_TF = (ROOT / "dev-ai-services.tf").read_text()
NOW = 1_800_000_000


# ---------------------------------------------------------------- an RSA key and GitHub-shaped tokens


def _prime(bits, rng):
    while True:
        n = rng.getrandbits(bits) | (1 << (bits - 1)) | 1
        if all(pow(a, n - 1, n) == 1 for a in (2, 3, 5, 7, 11, 13, 17, 19, 23)):
            return n


def _key():
    rng = random.Random(7)
    e = 65537
    while True:
        p, q = _prime(1024, rng), _prime(1024, rng)
        phi = (p - 1) * (q - 1)
        if p != q and phi % e:
            return p * q, e, pow(e, -1, phi)


N, E, D = _key()
K = (N.bit_length() + 7) // 8


def b64u(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def sign(signing_input, d=D):
    digest = hashlib.sha256(signing_input).digest()
    em = b"\x00\x01" + b"\xff" * (K - 3 - len(B.SHA256_PREFIX) - 32) + b"\x00" + B.SHA256_PREFIX + digest
    return pow(int.from_bytes(em, "big"), d, N).to_bytes(K, "big")


JWKS = {"keys": [{"kty": "RSA", "kid": "k1", "n": b64u(N.to_bytes(K, "big")), "e": b64u(E.to_bytes(3, "big"))}]}


def token(**over):
    claims = {"iss": B.ISSUER, "aud": "run-cloud-broker", "exp": NOW + 300, "iat": NOW - 5, "nbf": NOW - 5,
              "repository": "dolphin-labs-hq/dolphin-labs", "repository_id": "1330391842",
              "repository_owner_id": "316189183", "event_name": "pull_request", "run_id": "123", "actor": "ejc3",
              "ref": "refs/pull/9/merge", "workflow": "native"}
    claims.update(over)
    h = b64u(json.dumps({"alg": "RS256", "kid": "k1", "typ": "JWT"}).encode())
    p = b64u(json.dumps(claims).encode())
    return "%s.%s.%s" % (h, p, b64u(sign(("%s.%s" % (h, p)).encode())))


REPOS = {"dolphin-labs-hq/dolphin-labs": ("1330391842", "316189183")}


def verify(tok, now):
    B._JWKS.update(keys={}, at=0.0)
    return B.verify_github_token(tok, now, fetch=lambda url: JWKS)


# ---------------------------------------------------------------- fakes


class CCF(Exception):
    pass


class TCE(Exception):
    def __init__(self, reasons):
        super().__init__("cancelled")
        self.response = {"CancellationReasons": reasons}


class FakeDynamo:
    class exceptions:
        ConditionalCheckFailedException = CCF
        TransactionCanceledException = TCE

    def __init__(self):
        self.items = {}

    def _val(self, v):
        return int(float(v["N"])) if "N" in v else v["S"] if "S" in v else tuple(v.get("SS", ()))

    def _cond(self, item, expr, names, values):
        if not expr:
            return True
        names = names or {}
        env = {"item": item, "v": {k: self._val(x) for k, x in (values or {}).items()}}
        e = expr
        for k, n in sorted(names.items(), key=lambda kv: -len(kv[0])):
            e = e.replace(k, n)
        e = e.replace("(attribute_not_exists", "attribute_not_exists").replace("uploads) AND", "uploads AND")
        if e.startswith("attribute_not_exists(uploads) OR uploads < :max AND"):     # (A OR B) AND C
            rest = e.split(" AND ", 1)[1]
            return self._cond(item, rest, {}, values) and (
                "uploads" not in item or self._val(item["uploads"]) < self._val(values[":max"]))
        for alt in e.split(" OR "):
            ok = True
            for clause in alt.split(" AND "):
                clause = clause.strip()
                m = re.match(r"attribute_not_exists\((\w+)\)", clause)
                if m:
                    ok &= m.group(1) not in item
                    continue
                m = re.match(r"(\w+) (<=|<|=) (:\w+)", clause)
                a, op, b = m.groups()
                have = self._val(item[a]) if a in item else None
                want = env["v"][b]
                ok &= have is not None and {"<=": have <= want, "<": have < want, "=": have == want}[op]
            if ok:
                return True
        return False

    def update_item(self, TableName, Key, UpdateExpression, ConditionExpression=None, ExpressionAttributeNames=None,
                    ExpressionAttributeValues=None, ReturnValues=None):
        pk = Key["pk"]["S"]
        item = self.items.setdefault(pk, {"pk": {"S": pk}})
        if not self._cond(item, ConditionExpression, ExpressionAttributeNames, ExpressionAttributeValues):
            if len(item) == 1:
                del self.items[pk]
            raise CCF()
        names = ExpressionAttributeNames or {}
        values = ExpressionAttributeValues or {}
        expr = UpdateExpression
        for k, n in sorted(names.items(), key=lambda kv: -len(kv[0])):
            expr = expr.replace(k, n)
        if expr.startswith("ADD "):
            for part in expr[4:].split(","):
                a, v = part.split()
                if "SS" in values[v]:
                    item[a] = {"SS": sorted(set(item.get(a, {}).get("SS", [])) | set(values[v]["SS"]))}
                else:
                    cur = self._val(item[a]) if a in item else 0
                    item[a] = {"N": str(cur + self._val(values[v]))}
        elif expr.startswith("REMOVE "):
            item.pop(expr[7:].strip(), None)
        else:
            for part in expr[4:].split(","):
                a, v = [s.strip() for s in part.split("=")]
                item[a] = values[v]
        if ReturnValues == "ALL_NEW":
            return {"Attributes": dict(item)}
        return {}

    def transact_write_items(self, TransactItems):
        reasons, failed = [], False
        for t in TransactItems:
            if "Put" in t:
                ok = t["Put"]["Item"]["pk"]["S"] not in self.items
            else:
                u = t["Update"]
                ok = self._cond(self.items.get(u["Key"]["pk"]["S"], {}), u.get("ConditionExpression"),
                                u.get("ExpressionAttributeNames"), u.get("ExpressionAttributeValues"))
            reasons.append({"Code": "None" if ok else "ConditionalCheckFailed"})
            failed |= not ok
        if failed:
            raise TCE(reasons)
        for t in TransactItems:
            if "Put" in t:
                self.items[t["Put"]["Item"]["pk"]["S"]] = dict(t["Put"]["Item"])
            else:
                u = dict(t["Update"])
                u.pop("TableName", None)
                self.update_item("t", **u)

    def put_item(self, TableName, Item, ConditionExpression=None):
        if Item["pk"]["S"] in self.items:
            raise CCF()
        self.items[Item["pk"]["S"]] = dict(Item)

    def get_item(self, TableName, Key, ConsistentRead=False):
        item = self.items.get(Key["pk"]["S"])
        return {"Item": dict(item)} if item else {}

    def scan(self, TableName, FilterExpression, ExpressionAttributeNames, ExpressionAttributeValues, **kw):
        return {"Items": [dict(i) for k, i in self.items.items()
                          if k.startswith("lease#") and i.get("state", {}).get("S") in ("active", "ending")]}

    def n(self, pk, attr):
        item = self.items.get(pk, {})
        return self._val(item[attr]) if attr in item else 0


class FakeRunCloud:
    def __init__(self):
        self.calls = []
        self.sessions = {"other-1": {"id": "other-1", "tags": {"lease": "someoneelse"}}}
        self.next = 0
        self.refuse_create = False
        self.lose_create = False
        self.replay_of = None
        self.assets = 0
        self.deleted_assets = []

    def __call__(self, method, url, headers, body, timeout):
        assert headers["Authorization"] == "Bearer real-key", headers
        path = url[len("https://api.run.cloud"):]
        self.calls.append((method, path, json.loads(body) if body else None))
        if method == "POST" and path == "/run-cloud/ios":
            if self.refuse_create:
                return 503, {"Content-Type": "application/json"}, b'{"error": "no capacity"}'
            self.next += 1
            sid = "sess-%d" % self.next
            self.sessions[sid] = {"id": sid, "tags": json.loads(body).get("tags", {})}
            if self.lose_create:      # the session is made but the answer never arrives
                raise TimeoutError("read timed out")
            answer = dict(self.sessions[sid], status="active")
            if self.replay_of:        # an idempotent replay: run.cloud hands back an earlier session
                answer = dict(self.sessions[self.replay_of], status="active")
            return 201, {"Content-Type": "application/json"}, json.dumps(answer).encode()
        if method == "POST" and path == "/run-cloud/assets/uploads":
            self.assets += 1
            return 200, {"Content-Type": "application/json"}, json.dumps(
                {"asset": {"id": "as_%d" % self.assets}, "upload": {"url": "https://storage.example.com/x", "headers": {}},
                 "reused": False}).encode()
        if method == "GET" and path.split("?")[0] == "/run-cloud/ios":
            want = dict(urllib.parse.parse_qsl(path.split("?", 1)[1])) if "?" in path else {}
            rows = [r for r in self.sessions.values()
                    if "tag" not in want or "lease:" + r.get("tags", {}).get("lease", "") == want["tag"]]
            return 200, {"Content-Type": "application/json"}, json.dumps({"sessions": rows, "nextCursor": "x"}).encode()
        if method == "DELETE" and path.startswith("/run-cloud/assets/"):
            self.deleted_assets.append(path.rsplit("/", 1)[1])
            return 204, {}, b""
        if method == "DELETE" and path.startswith("/run-cloud/ios/"):
            self.sessions.pop(path.rsplit("/", 1)[1], None)
            return 204, {}, b""
        if path.endswith("/screenshot"):
            return 200, {"Content-Type": "image/png"}, b"\x89PNG..."
        return 200, {"Content-Type": "application/json"}, b'{"ok": true, "echo": "real-key"}'


class World:
    def __init__(self):
        self.db = FakeDynamo()
        self.store = B.Store(self.db, "t")
        self.rc = FakeRunCloud()
        self.logs = []
        self.now = NOW

    def rc_client(self):
        return B.RunCloud("real-key", self.rc, "https://api.run.cloud")

    def http(self, method, path, auth=None, body=None, query=""):
        event = {"requestContext": {"http": {"method": method}}, "rawPath": path, "rawQueryString": query,
                 "headers": {"Authorization": "Bearer " + auth} if auth else {},
                 "body": json.dumps(body) if body is not None else None}
        out = B.handle_http(event, self.store, lambda: B.RunCloud("real-key", self.rc, "https://api.run.cloud"), self.now,
                            log=self.logs.append, verify=verify)
        return out["statusCode"], (json.loads(out["body"]) if out["headers"]["Content-Type"] == "application/json" and out.get("body") else out)

    def lease(self, minutes=20, **claims):
        status, body = self.http("POST", "/v1/leases", token(**claims), {"minutes": minutes})
        assert status == 201, body
        return body


class AuthTests(unittest.TestCase):
    def setUp(self):
        B.CONFIG.update(repos=dict(REPOS), audience="run-cloud-broker")

    def test_a_good_token_passes(self):
        self.assertEqual(verify(token(), NOW)["repository"], "dolphin-labs-hq/dolphin-labs")

    def test_a_bad_token_is_refused(self):
        bad = token()
        h, p, s = bad.split(".")
        tampered = json.loads(B.b64url(p))
        tampered["repository"] = "dolphin-labs-hq/dolphin-labs"
        tampered["actor"] = "someone-else"
        forged = "%s.%s.%s" % (h, b64u(json.dumps(tampered).encode()), s)
        cases = {
            "signature": forged,
            "audience": token(aud="sts.amazonaws.com"),
            "issuer": token(iss="https://evil.example.com"),
            "expired": token(exp=NOW - 120),
            "repository": token(repository="someone/fork"),
            "alg": ".".join([b64u(json.dumps({"alg": "none", "kid": "k1"}).encode()), bad.split(".")[1], ""]),
            "garbage": "not.a.jwt",
        }
        for name, tok in cases.items():
            with self.subTest(name), self.assertRaises(B.HttpError):
                verify(tok, NOW)

    def test_the_repository_is_pinned_by_id_and_pull_request_target_is_refused(self):
        for name, tok in {"repository_id": token(repository_id="999"), "owner_id": token(repository_owner_id="1"),
                          "pull_request_target": token(event_name="pull_request_target")}.items():
            with self.subTest(name), self.assertRaises(B.HttpError) as cm:
                verify(tok, NOW)
            self.assertEqual(cm.exception.status, 403)

    def test_a_token_whose_parts_are_not_objects_is_refused_not_a_crash(self):
        sig = b64u(b"x" * K)
        for header, body in (([1], {}), ({"alg": "RS256", "kid": "k1"}, [1]), ("s", "s"), (None, None)):
            with self.subTest(header=header, body=body), self.assertRaises(B.HttpError) as cm:
                verify("%s.%s.%s" % (b64u(json.dumps(header).encode()), b64u(json.dumps(body).encode()), sig), NOW)
            self.assertEqual(cm.exception.status, 401)

    def test_github_keys_unreachable_is_503_and_not_retried_at_once(self):
        calls = []

        def down(url):
            calls.append(url)
            raise OSError("down")
        B._JWKS.update(keys={}, at=0.0)
        statuses = []
        for _ in range(3):
            with self.assertRaises(B.HttpError) as cm:
                B.verify_github_token(token(), NOW, fetch=down)
            statuses.append(cm.exception.status)
        self.assertEqual(statuses, [503, 401, 401])     # GitHub's keys down is a 503, not "your token is bad"
        self.assertEqual(len(calls), 1)

    def test_a_signature_from_another_key_is_refused(self):
        h, p, _ = token().split(".")                  # a payload that would pass every other check
        with self.assertRaises(B.HttpError) as cm:
            verify("%s.%s.%s" % (h, p, b64u(sign(("%s.%s" % (h, p)).encode(), d=D + 2))), NOW)
        self.assertEqual((cm.exception.status, cm.exception.message), (401, "bad signature"))


class LeaseTests(unittest.TestCase):
    def setUp(self):
        B.CONFIG.update(repos=dict(REPOS), max_lease=30, max_total=55, max_active_repo=2,
                        max_active=3, daily=100, idle_cap_seconds=300)
        self.w = World()

    def test_a_lease_needs_a_github_token_and_gets_its_own(self):
        self.assertEqual(self.w.http("POST", "/v1/leases", None, {})[0], 401)
        lease = self.w.lease(minutes=999)
        self.assertEqual(lease["minutes"], 30)                      # capped
        self.assertTrue(lease["token"].startswith("rcl_" + lease["lease_id"] + "."))
        stored = self.w.db.items["lease#" + lease["lease_id"]]
        self.assertNotIn(lease["token"], json.dumps(stored))         # only its hash is kept
        self.assertEqual(stored["run_id"]["S"], "123")
        self.assertEqual(self.w.http("GET", "/v1/leases/" + lease["lease_id"], lease["token"])[1]["state"], "active")

    def test_limits_per_repository_and_per_day(self):
        self.w.lease(minutes=10)
        self.w.lease(minutes=10)
        status, body = self.w.http("POST", "/v1/leases", token(), {"minutes": 10})
        self.assertEqual((status, body["error"]), (429, "too many leases open for this repository"))
        self.assertEqual(self.w.db.n("active#*", "n"), 2)            # the refused one gave its global slot back
        self.assertEqual(self.w.db.n("day#2027-01-15", "minutes"), 20)
        B.CONFIG["max_active_repo"] = 10
        self.w.lease(minutes=30)
        status, body = self.w.http("POST", "/v1/leases", token(), {"minutes": 30})
        self.assertEqual(status, 429)                                # 3 open: the global cap

    def test_the_daily_budget(self):
        B.CONFIG.update(max_active_repo=10, max_active=10, daily=40)
        self.w.lease(minutes=30)
        status, body = self.w.http("POST", "/v1/leases", token(), {"minutes": 30})
        self.assertEqual((status, body["error"]), (429, "today's lease budget is spent"))

    def test_renew_moves_the_expiry_up_to_the_maximum(self):
        lease = self.w.lease(minutes=30)
        path = "/v1/leases/%s/renew" % lease["lease_id"]
        status, body = self.w.http("POST", path, lease["token"], {"minutes": 30})
        self.assertEqual(status, 200)
        self.assertEqual(body["expires_at"], body["max_expires_at"])  # 30 + 30 capped at 55
        self.assertEqual(self.w.http("POST", path, lease["token"], {"minutes": 5})[0], 409)

    def test_cancel_deletes_the_session_and_frees_the_slot(self):
        lease = self.w.lease()
        tok = lease["token"]
        self.w.http("POST", "/run-cloud/ios", tok, {"inactivityTimeout": "2m", "hardTimeout": "30m"})
        sid = self.w.db.items["lease#" + lease["lease_id"]]["session_id"]["S"]
        status, body = self.w.http("DELETE", "/v1/leases/" + lease["lease_id"], tok)
        self.assertEqual((status, body["state"]), (200, "ended"))
        self.assertNotIn(sid, self.w.rc.sessions)
        self.assertEqual(self.w.db.n("active#*", "n"), 0)
        self.assertEqual(self.w.http("GET", "/v1/leases/" + lease["lease_id"], tok)[0], 410)

    def test_a_lease_token_opens_only_its_lease(self):
        a, b = self.w.lease(), self.w.lease()
        self.assertEqual(self.w.http("GET", "/v1/leases/" + b["lease_id"], a["token"])[0], 403)
        wrong = "rcl_%s.%s" % (a["lease_id"], "x" * 43)
        self.assertEqual(self.w.http("GET", "/v1/leases/" + a["lease_id"], wrong)[0], 401)

    def test_a_refused_lease_changes_no_counter(self):
        B.CONFIG.update(max_active_repo=1)
        self.w.lease(minutes=10)
        before = {k: dict(v) for k, v in self.w.db.items.items() if not k.startswith("lease#")}
        self.assertEqual(self.w.http("POST", "/v1/leases", token(), {"minutes": 10})[0], 429)
        after = {k: dict(v) for k, v in self.w.db.items.items() if not k.startswith("lease#")}
        self.assertEqual(before, after)

    def test_a_first_charge_over_the_daily_limit_is_refused(self):
        B.CONFIG.update(daily=10, max_lease=30)
        status, body = self.w.http("POST", "/v1/leases", token(), {"minutes": 20})
        self.assertEqual((status, body["error"]), (429, "today's lease budget is spent"))
        self.assertEqual(self.w.db.n("active#*", "n"), 0)

    def test_two_renewals_of_the_same_read_cannot_both_commit(self):
        lease = self.w.lease(minutes=20)
        stale = self.w.store.get_lease(lease["lease_id"])
        self.assertEqual(self.w.http("POST", "/v1/leases/%s/renew" % lease["lease_id"], lease["token"], {"minutes": 10})[0], 200)
        with self.assertRaises(B.HttpError) as cm:
            B.renew_lease(self.w.store, stale, {"minutes": 20}, NOW)
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(self.w.db.n("day#2027-01-15", "minutes"), 30)          # charged once, 20 + 10

    def test_the_sweep_claims_a_lease_before_deleting_and_a_late_renewal_fails(self):
        lease = self.w.lease(minutes=10)
        self.w.http("POST", "/run-cloud/ios", lease["token"], {})
        stale = self.w.store.get_lease(lease["lease_id"])
        rc = B.RunCloud("real-key", self.w.rc, "https://api.run.cloud")
        self.assertEqual(B.sweep(self.w.store, rc, NOW + 601, lambda r: None)["ended"], 1)
        with self.assertRaises(B.HttpError):
            B.renew_lease(self.w.store, stale, {"minutes": 10}, NOW + 590)
        # and the other way round: a renewal that committed first keeps the sweep away
        other = self.w.lease(minutes=10)
        self.w.http("POST", "/v1/leases/%s/renew" % other["lease_id"], other["token"], {"minutes": 10})
        self.assertFalse(B.release(self.w.store, rc, self.w.store.get_lease(other["lease_id"]) | {"expires_at": NOW},
                                   "expired", NOW + 601, expired_only=True))

    def test_a_failed_cleanup_is_retried_by_the_sweep(self):
        lease = self.w.lease(minutes=10)
        self.w.http("POST", "/run-cloud/ios", lease["token"], {})
        rc = B.RunCloud("real-key", self.w.rc, "https://api.run.cloud")
        real = self.w.rc.__class__
        self.w.rc.__class__ = type("Down", (FakeRunCloud,), {"__call__": lambda self, *a: (503, {}, b"")})
        with self.assertRaises(RuntimeError):
            B.sweep(self.w.store, rc, NOW + 601, lambda r: None)
        self.assertEqual(self.w.store.get_lease(lease["lease_id"])["state"], "ending")
        self.w.rc.__class__ = real
        self.assertEqual(B.sweep(self.w.store, rc, NOW + 700, lambda r: None)["ended"], 1)
        self.assertEqual(self.w.db.n("active#*", "n"), 0)

    def test_only_an_ended_lease_expires_from_the_table(self):
        lease = self.w.lease(minutes=10)
        self.assertNotIn("ttl", self.w.db.items["lease#" + lease["lease_id"]])
        self.w.http("DELETE", "/v1/leases/" + lease["lease_id"], lease["token"])
        self.assertIn("ttl", self.w.db.items["lease#" + lease["lease_id"]])

    def test_an_upload_that_finishes_after_the_lease_ended_is_deleted(self):
        lease = self.w.lease(minutes=10)
        store, real = self.w.store, B.Store.add_asset

        def ended_meanwhile(st, lease_id, asset_id):
            B.release(st, B.RunCloud("real-key", self.w.rc, "https://api.run.cloud"), st.get_lease(lease_id), "cancelled", NOW)
            return real(st, lease_id, asset_id)
        B.Store.add_asset = ended_meanwhile
        try:
            status, _ = self.w.http("POST", "/run-cloud/assets/uploads", lease["token"], {"filename": "a", "byteSize": 9})
        finally:
            B.Store.add_asset = real
        self.assertEqual(status, 410)
        self.assertEqual(self.w.rc.deleted_assets, ["as_1"])

    def test_a_cancel_refunds_what_a_renewal_committed_meanwhile(self):
        lease = self.w.lease(minutes=20)
        stale = self.w.store.get_lease(lease["lease_id"])
        self.w.http("POST", "/v1/leases/%s/renew" % lease["lease_id"], lease["token"], {"minutes": 10})
        self.assertEqual(self.w.db.n("day#2027-01-15", "minutes"), 30)
        self.assertTrue(B.release(self.w.store, B.RunCloud("real-key", self.w.rc, "https://api.run.cloud"), stale,
                                  "cancelled", NOW))
        self.assertEqual(self.w.db.n("day#2027-01-15", "minutes"), 0)       # all 30 back, not just the 20 it had read

    def test_every_request_logs_its_status(self):
        self.w.http("POST", "/v1/leases", None, {})
        lease = self.w.lease()
        self.w.http("GET", "/v1/leases/" + lease["lease_id"], lease["token"])
        self.w.http("GET", "/nowhere", lease["token"])
        self.assertEqual([r.get("status") for r in self.w.logs], [401, 201, 200, 404])

    def test_unused_minutes_go_back_to_the_day(self):
        lease = self.w.lease(minutes=30)
        self.w.http("POST", "/v1/leases/%s/renew" % lease["lease_id"], lease["token"], {"minutes": 10})
        self.assertEqual(self.w.db.n("day#2027-01-15", "minutes"), 40)
        self.w.now = NOW + 5 * 60
        self.w.http("DELETE", "/v1/leases/" + lease["lease_id"], lease["token"])
        self.assertEqual(self.w.db.n("day#2027-01-15", "minutes"), 5)          # 35 unused of 40
        self.assertEqual(self.w.db.n("active#*", "n"), 0)

    def test_the_sweep_ends_expired_leases(self):
        lease = self.w.lease(minutes=10)
        self.w.http("POST", "/run-cloud/ios", lease["token"], {})
        self.assertEqual(B.sweep(self.w.store, B.RunCloud("real-key", self.w.rc, "https://api.run.cloud"), NOW + 300, lambda r: None)["ended"], 0)
        self.assertEqual(B.sweep(self.w.store, B.RunCloud("real-key", self.w.rc, "https://api.run.cloud"), NOW + 601, lambda r: None)["ended"], 1)
        self.assertEqual(list(self.w.rc.sessions), ["other-1"])
        self.assertEqual(self.w.db.n("active#dolphin-labs-hq/dolphin-labs", "n"), 0)
        self.w.now = NOW + 601
        self.assertEqual(self.w.http("POST", "/run-cloud/ios/sess-1/interactions", lease["token"], {})[0], 410)


class ProxyTests(unittest.TestCase):
    def setUp(self):
        B.CONFIG.update(repos=dict(REPOS), max_lease=30, max_total=55, max_active_repo=3,
                        max_active=6, daily=600, idle_cap_seconds=300)
        self.w = World()
        self.lease = self.w.lease(minutes=20)
        self.tok = self.lease["token"]

    def create(self, body):
        return self.w.http("POST", "/run-cloud/ios", self.tok, body)

    def test_create_caps_timeouts_tags_the_lease_and_drops_keep(self):
        status, body = self.create({"inactivityTimeout": "1h", "hardTimeout": "5h", "tags": {"keep": "true", "pr": "9"}})
        self.assertEqual(status, 201)
        sent = self.w.rc.calls[-1][2]
        self.assertEqual(sent["inactivityTimeout"], "300s")
        self.assertEqual(sent["hardTimeout"], "55m")
        self.assertEqual(sent["tags"], {"pr": "9", "lease": self.lease["lease_id"]})
        self.create({})
        self.assertEqual(self.create({})[0], 409)                    # one session per lease

    def test_none_disables_nothing(self):
        self.create({"inactivityTimeout": "none", "hardTimeout": None})
        sent = self.w.rc.calls[-1][2]
        self.assertEqual((sent["inactivityTimeout"], sent["hardTimeout"]), ("300s", "55m"))

    def test_list_shows_only_this_lease_session(self):
        self.create({})
        status, body = self.w.http("GET", "/run-cloud/ios", self.tok)
        self.assertEqual([s["id"] for s in body["sessions"]], ["sess-1"])
        self.assertNotIn("nextCursor", body)

    def test_only_the_lease_session_and_never_its_tags(self):
        self.create({})
        self.assertEqual(self.w.http("POST", "/run-cloud/ios/sess-1/interactions", self.tok, {"action": "tap"})[0], 200)
        self.assertEqual(self.w.http("POST", "/run-cloud/ios/other-1/interactions", self.tok, {})[0], 403)
        self.assertEqual(self.w.http("POST", "/run-cloud/ios/sess-1/tags", self.tok, {"tags": {"keep": "true"}})[0], 403)
        self.assertEqual(self.w.http("PATCH", "/run-cloud/ios/sess-1/tags", self.tok, {"tags": {"keep": "true"}})[0], 403)
        self.assertEqual(self.w.http("DELETE", "/run-cloud/ios/other-1", self.tok)[0], 403)

    def test_everything_else_is_refused(self):
        for method, path in (("GET", "/run-cloud/sandboxes"), ("POST", "/run-cloud/boxes"), ("GET", "/run-cloud/usage"),
                             ("DELETE", "/run-cloud/api-keys/self"), ("GET", "/run-cloud/assets"),
                             ("POST", "/run-cloud/android"), ("GET", "/run-cloud/me")):
            with self.subTest(path):
                self.assertEqual(self.w.http(method, path, self.tok, {})[0], 403)
        self.assertEqual(len(self.w.rc.calls), 0)

    def test_no_path_reaches_another_route(self):
        self.create({})
        tricks = [
            ("POST", "/run-cloud/ios/sess-1/../../sandboxes"), ("POST", "/run-cloud/ios/sess-1/%2e%2e/%2e%2e/boxes"),
            ("PATCH", "/run-cloud/ios/sess-1/%74ags"), ("POST", "/run-cloud/ios/sess-1//tags"),
            ("POST", "/run-cloud/ios/sess-1/TAGS"), ("POST", "/run-cloud/ios/sess-1/a%2Fb"),
            ("GET", "/run-cloud/assets/.."), ("GET", "/run-cloud/assets/../api-keys"),
            ("POST", "/run-cloud/assets/../../run-cloud/sandboxes/finalize"), ("GET", "/run-cloud/ios/sess-1/./x"),
            ("PUT", "/run-cloud/ios/sess-1"), ("PATCH", "/run-cloud/ios/sess-1"), ("POST", "/run-cloud/ios/sess-1"),
            ("GET", "/run-cloud/ios/sess-1/a/b/c/d"), ("GET", "/run-cloud/ios/sess-1/a\\b"),
            ("GET", "/run-cloud/ios/sess-1/.hidden"),
        ]
        calls = len(self.w.rc.calls)
        for method, path in tricks:
            with self.subTest(method=method, path=path):
                self.assertIn(self.w.http(method, path, self.tok, {})[0], (400, 403))
        self.assertEqual(len(self.w.rc.calls), calls)

    def test_the_forwarded_path_is_rebuilt_and_the_query_narrowed(self):
        self.create({})
        self.w.http("GET", "/run-cloud/ios/sess-1/logs", self.tok, query="since=5&orgId=other&all=1&tag=lease:x")
        self.assertEqual(self.w.rc.calls[-1][1], "/run-cloud/ios/sess-1/logs?since=5")
        self.w.http("GET", "/run-cloud/ios", self.tok, query="all=1&orgId=x")
        self.assertEqual(self.w.rc.calls[-1][1], "/run-cloud/ios?tag=lease%3A" + self.lease["lease_id"])

    def test_create_keeps_only_session_fields(self):
        self.assertEqual(self.create({"orgId": "another-org"})[0], 400)
        self.assertEqual(self.create({"persistent": True})[0], 400)
        self.assertEqual(self.create({"devHost": "10.0.0.1"})[0], 400)
        self.assertEqual(self.create({"inactivityTimeout": "1s", "displayName": "smoke",
                                      "tags": {"KEEP": "true", "Lease": "x"}})[0], 201)
        sent = self.w.rc.calls[-1][2]
        self.assertEqual(sent["inactivityTimeout"], "30s")            # at least 30 s, so a session is usable
        self.assertEqual(sent["tags"], {"lease": self.lease["lease_id"]})
        self.assertEqual(sent["displayName"], "smoke")

    def test_the_pinned_cli_create_body_passes(self):
        # runcloud 0.2.234 `ios create --display-name --inactivity-timeout 2m --hard-timeout 30m --device-name --install`
        self.w.http("POST", "/run-cloud/assets/uploads", self.tok, {"filename": "a.zip", "byteSize": 9})
        body = {"displayName": "gww-runcloud-ab", "tags": {}, "installAssets": ["as_1"], "inactivityTimeout": "2m",
                "hardTimeout": "30m", "codec": "auto", "platformName": "iOS", "runcloud:options": {"deviceName": "iPhone 17"}}
        self.assertEqual(self.create(body)[0], 201)
        self.assertEqual(self.w.rc.calls[-1][2]["runcloud:options"], {"deviceName": "iPhone 17"})

    def test_a_replayed_create_never_hands_over_another_lease_session(self):
        other = self.w.lease()
        self.w.http("POST", "/run-cloud/ios", other["token"], {"idempotencyKey": "k1"})
        sent = self.w.rc.calls[-1][2]["idempotencyKey"]
        self.assertTrue(sent.startswith(other["lease_id"] + ":") and len(sent) == 53)       # scoped to the lease
        self.w.rc.replay_of = "sess-1"
        self.assertEqual(self.create({"idempotencyKey": "k1"})[0], 409)
        self.assertIn("sess-1", self.w.rc.sessions)                       # not deleted: it is the other lease's
        self.assertNotIn("session_id", self.w.db.items["lease#" + self.lease["lease_id"]])

    def test_the_session_delete_takes_no_query(self):
        self.create({})
        self.w.http("DELETE", "/run-cloud/ios/sess-1", self.tok, query="saveState=1")
        deletes = [c[1] for c in self.w.rc.calls if c[0] == "DELETE"]
        self.assertEqual(deletes, ["/run-cloud/ios/sess-1"])

    def test_restore_state_is_refused(self):
        self.assertEqual(self.create({"restoreState": "st_1"})[0], 400)

    def test_a_late_session_after_a_refused_create_is_deleted_with_the_lease(self):
        self.w.rc.refuse_create = True
        self.assertEqual(self.create({})[0], 503)
        self.w.rc.refuse_create = False
        self.w.rc.sessions["late"] = {"id": "late", "tags": {"lease": self.lease["lease_id"]}}   # appeared after the check
        self.assertEqual(self.create({})[0], 201)
        self.w.http("DELETE", "/v1/leases/" + self.lease["lease_id"], self.tok)
        self.assertEqual(list(self.w.rc.sessions), ["other-1"])

    def test_bad_bodies_and_paths_are_4xx_not_500(self):
        self.create({})
        self.assertEqual(self.w.http("DELETE", "/run-cloud/ios", self.tok)[0], 403)
        self.assertEqual(self.w.http("POST", "/v1/leases/%s/renew" % self.lease["lease_id"], self.tok, [])[0], 400)
        self.assertEqual(self.w.http("POST", "/v1/leases", token(), "x")[0], 400)
        fresh = self.w.lease()
        self.assertEqual(self.w.http("POST", "/run-cloud/ios", fresh["token"], {"hardTimeout": "9" * 5000})[0], 400)

    def test_a_contended_transaction_is_retried(self):
        real = self.w.db.transact_write_items
        tries = []

        def flaky(TransactItems):
            tries.append(1)
            if len(tries) < 3:
                raise TCE([{"Code": "TransactionConflict"}] * len(TransactItems))
            return real(TransactItems=TransactItems)
        self.w.db.transact_write_items = flaky
        self.assertEqual(self.w.http("DELETE", "/v1/leases/" + self.lease["lease_id"], self.tok)[0], 200)
        self.assertEqual(len(tries), 3)

    def test_deleting_the_session_also_cleans_up_tagged_sessions_and_uploads(self):
        self.w.http("POST", "/run-cloud/assets/uploads", self.tok, {"filename": "a.zip", "byteSize": 9})
        self.create({})
        self.w.rc.sessions["stray"] = {"id": "stray", "tags": {"lease": self.lease["lease_id"]}}
        self.assertEqual(self.w.http("DELETE", "/run-cloud/ios/sess-1", self.tok)[0], 204)
        self.assertEqual(list(self.w.rc.sessions), ["other-1"])
        self.assertEqual(self.w.rc.deleted_assets, ["as_1"])
        self.assertEqual(self.w.db.n("active#*", "n"), 0)

    def test_session_calls_name_only_the_lease_assets_and_the_uploads_go_with_the_lease(self):
        self.w.http("POST", "/run-cloud/assets/uploads", self.tok, {"filename": "a.zip", "byteSize": 9})
        self.create({})
        ok = self.w.http("POST", "/run-cloud/ios/sess-1/install", self.tok, {"assetId": "as_1"})[0]
        self.assertEqual(ok, 200)
        for body in ({"assetId": "as_9"}, {"assetIds": ["as_1", "as_9"]}, {"media": {"assetId": "as_9"}}, {"assetId": ["x"]}):
            with self.subTest(body=body):
                self.assertEqual(self.w.http("POST", "/run-cloud/ios/sess-1/camera-video", self.tok, body)[0], 403)
        self.assertEqual(self.w.http("DELETE", "/run-cloud/assets/as_1", self.tok)[0], 204)
        self.assertEqual(self.w.http("DELETE", "/run-cloud/assets/as_9", self.tok)[0], 403)
        self.w.http("DELETE", "/v1/leases/" + self.lease["lease_id"], self.tok)
        self.assertIn("as_1", self.w.rc.deleted_assets)

    def test_create_options_are_checked(self):
        self.w.http("POST", "/run-cloud/assets/uploads", self.tok, {"filename": "a.zip", "byteSize": 9})
        self.assertEqual(self.create({"placementAssetId": ["as_1"]})[0], 403)          # not a 500
        self.assertEqual(self.create({"runcloud:options": {"deviceName": "x", "hostId": "h"}})[0], 400)
        self.assertEqual(self.create({"runcloud:options": "x"})[0], 400)
        self.assertEqual(self.create({"runcloud:options": {"capabilities": ["push"], "platformVersion": "26.5"}})[0], 201)

    def test_a_refused_upload_gives_its_slot_back(self):
        real = self.w.rc.__call__
        B.CONFIG["max_uploads"] = 1
        try:
            self.w.rc.__class__ = type("Refusing", (FakeRunCloud,), {"__call__": lambda self, m, u, h, b, t: (
                (429, {"Content-Type": "application/json"}, b'{"error":"slow down"}') if u.endswith("/uploads")
                else real(m, u, h, b, t))})
            self.assertEqual(self.w.http("POST", "/run-cloud/assets/uploads", self.tok, {"filename": "a", "byteSize": 9})[0], 429)
            self.w.rc.__class__ = FakeRunCloud
            self.assertEqual(self.w.http("POST", "/run-cloud/assets/uploads", self.tok, {"filename": "a", "byteSize": 9})[0], 200)
        finally:
            B.CONFIG["max_uploads"] = 4

    def test_every_attribute_in_an_expression_is_aliased(self):
        src = (ROOT / "scripts" / "run-cloud-broker.py").read_text()
        for expr in re.findall(r'(?:Update|Condition|Filter)Expression"?\s*[:=]\s*"([^"]+)"', src):
            bare = [w for w in re.findall(r"(?<![#:\w])([a-z_]+)(?![\w(])", expr)
                    if w not in ("pk",) and w.upper() not in ("SET", "ADD", "REMOVE", "AND", "OR")]
            self.assertEqual(bare, [], expr)      # MINUTES and friends are DynamoDB reserved words

    def test_a_refused_create_can_be_tried_again(self):
        self.w.rc.refuse_create = True
        self.w.rc.sessions["ghost"] = {"id": "ghost", "tags": {"lease": self.lease["lease_id"]}}   # made despite the 503
        self.assertEqual(self.create({})[0], 503)
        self.assertNotIn("ghost", self.w.rc.sessions)
        self.w.rc.refuse_create = False
        self.assertEqual(self.create({})[0], 201)

    def test_a_create_whose_answer_is_lost_is_deleted_by_its_tag(self):
        self.w.rc.lose_create = True
        self.assertEqual(self.create({})[0], 500)                    # the function died mid-create, as far as anyone knows
        self.w.rc.lose_create = False
        made = [sid for sid, r in self.w.rc.sessions.items() if r["tags"].get("lease") == self.lease["lease_id"]]
        self.assertEqual(len(made), 1)
        self.assertEqual(self.create({})[0], 409)                    # no second session while the first is unaccounted for
        self.assertEqual(self.w.http("DELETE", "/v1/leases/" + self.lease["lease_id"], self.tok)[0], 200)
        self.assertEqual(list(self.w.rc.sessions), ["other-1"])

    def test_an_internal_error_is_a_500_without_details(self):
        self.create({})
        def boom(*a):
            raise KeyError("secret detail")
        self.w.rc.__class__ = type("Broken", (FakeRunCloud,), {"__call__": lambda self, *a: boom()})
        status, body = self.w.http("GET", "/run-cloud/ios/sess-1/logs", self.tok)
        self.assertEqual((status, body), (500, {"error": "internal error"}))
        self.assertNotIn("secret detail", json.dumps(self.w.logs))

    def test_asset_upload_paths_pass(self):
        up = {"filename": "a.zip", "byteSize": 1000, "contentType": "application/zip"}
        self.assertEqual(self.w.http("POST", "/run-cloud/assets/uploads", self.tok, up)[0], 200)
        self.assertEqual(self.w.http("POST", "/run-cloud/assets/uploads", self.tok, dict(up, orgId="o"))[0], 400)
        self.assertEqual(self.w.http("POST", "/run-cloud/assets/uploads", self.tok, dict(up, byteSize=3 * 1024 ** 3))[0], 400)
        self.assertEqual(self.w.http("POST", "/run-cloud/assets/uploads", self.tok, {"filename": "a"})[0], 400)
        self.assertEqual(self.w.http("POST", "/run-cloud/assets/as_1/finalize", self.tok, {})[0], 200)
        self.assertEqual(self.w.rc.calls[-1][1], "/run-cloud/assets/as_1/finalize")
        self.assertEqual(self.w.http("GET", "/run-cloud/assets/as_1", self.tok)[0], 200)
        self.w.rc.assets = 50                                         # someone else's asset
        self.assertEqual(self.w.http("GET", "/run-cloud/assets/as_7", self.tok)[0], 403)
        self.assertEqual(self.create({"installAssets": ["as_7"]})[0], 403)
        self.assertEqual(self.create({"placementAssetId": "as_7"})[0], 403)
        for _ in range(B.CONFIG["max_uploads"] - 1):
            self.assertEqual(self.w.http("POST", "/run-cloud/assets/uploads", self.tok, up)[0], 200)
        self.assertEqual(self.w.http("POST", "/run-cloud/assets/uploads", self.tok, up)[0], 429)

    def test_the_key_never_leaves(self):
        self.create({})
        status, body = self.w.http("POST", "/run-cloud/ios/sess-1/interactions", self.tok, {})
        self.assertNotIn("real-key", json.dumps(body))
        self.assertNotIn("real-key", json.dumps(self.w.logs))
        self.assertNotIn(self.tok, json.dumps(self.w.logs))

    def test_binary_answers_are_base64(self):
        self.create({})
        out = B.handle_http({"requestContext": {"http": {"method": "GET"}}, "rawPath": "/run-cloud/ios/sess-1/screenshot",
                             "headers": {"authorization": "Bearer " + self.tok}}, self.w.store,
                            lambda: B.RunCloud("real-key", self.w.rc, "https://api.run.cloud"), NOW, log=lambda r: None, verify=verify)
        self.assertTrue(out["isBase64Encoded"])
        self.assertEqual(base64.b64decode(out["body"]), b"\x89PNG...")

    def test_deleting_the_session_ends_the_lease(self):
        self.create({})
        self.assertEqual(self.w.http("DELETE", "/run-cloud/ios/sess-1", self.tok)[0], 204)
        self.assertEqual(self.w.http("GET", "/v1/leases/" + self.lease["lease_id"], self.tok)[0], 410)
        self.assertEqual(self.w.db.n("active#*", "n"), 0)


class TerraformTests(unittest.TestCase):
    def test_the_function_url_and_the_secret(self):
        self.assertIn('authorization_type = "NONE"', TF)   # its own auth: GitHub OIDC, then lease tokens
        self.assertIn("aws_iam_role.run_cloud_broker.arn", SECRETS_TF)   # the key's resource policy names the broker
        self.assertNotIn("AWSLambdaBasicExecutionRole", TF)
        self.assertIn('rate(1 minute)', TF)
        for name in ("MAX_LEASE_MINUTES", "MAX_TOTAL_MINUTES", "MAX_ACTIVE_PER_REPO", "MAX_ACTIVE", "DAILY_MINUTES",
                     "ALLOWED_REPOSITORIES", "AUDIENCE"):
            self.assertIn(name, TF)

    def test_the_public_url_has_both_permissions_and_a_concurrency_cap(self):
        self.assertRegex(TF, r'action\s+= "lambda:InvokeFunctionUrl"[\s\S]*?function_url_auth_type\s+= "NONE"')
        self.assertRegex(TF, r'action\s+= "lambda:InvokeFunction"[\s\S]*?invoked_via_function_url\s+= true')
        self.assertRegex(TF, r"reserved_concurrent_executions\s+= \d+")
        self.assertIn('pattern        = "{ $.event = \\"sweep-summary\\" }"', TF)   # the alarm counts finished sweeps
        self.assertIn('repository_id', TF)

    def test_the_lease_fits_under_the_reaper(self):
        total = int(re.search(r'variable "run_cloud_broker_max_total_minutes" \{.*?default\s+= (\d+)', TF, re.S).group(1))
        reaper = int(re.search(r'variable "run_cloud_reaper_max_age_minutes" \{.*?default\s+= (\d+)',
                               (ROOT / "run-cloud-reaper.tf").read_text(), re.S).group(1))
        self.assertLess(total, reaper)


if __name__ == "__main__":
    unittest.main(buffer=True)
