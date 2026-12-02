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
              "repository": "dolphin-labs-hq/dolphin-labs", "run_id": "123", "actor": "ejc3", "ref": "refs/pull/9/merge",
              "workflow": "native"}
    claims.update(over)
    h = b64u(json.dumps({"alg": "RS256", "kid": "k1", "typ": "JWT"}).encode())
    p = b64u(json.dumps(claims).encode())
    return "%s.%s.%s" % (h, p, b64u(sign(("%s.%s" % (h, p)).encode())))


def verify(tok, now):
    B._JWKS.update(keys={}, at=0.0)
    return B.verify_github_token(tok, now, fetch=lambda url: JWKS)


# ---------------------------------------------------------------- fakes


class CCF(Exception):
    pass


class FakeDynamo:
    class exceptions:
        ConditionalCheckFailedException = CCF

    def __init__(self):
        self.items = {}

    def _val(self, v):
        return int(float(v["N"])) if "N" in v else v["S"]

    def _cond(self, item, expr, names, values):
        if not expr:
            return True
        names = names or {}
        env = {"item": item, "v": {k: self._val(x) for k, x in (values or {}).items()}}
        e = expr
        for k, n in names.items():
            e = e.replace(k, n)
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
                    ExpressionAttributeValues=None):
        pk = Key["pk"]["S"]
        item = self.items.setdefault(pk, {"pk": {"S": pk}})
        if not self._cond(item, ConditionExpression, ExpressionAttributeNames, ExpressionAttributeValues):
            if len(item) == 1:
                del self.items[pk]
            raise CCF()
        names = ExpressionAttributeNames or {}
        values = ExpressionAttributeValues or {}
        expr = UpdateExpression
        for k, n in names.items():
            expr = expr.replace(k, n)
        if expr.startswith("ADD "):
            a, v = expr[4:].split()
            cur = self._val(item[a]) if a in item else 0
            item[a] = {"N": str(cur + self._val(values[v]))}
        else:
            for part in expr[4:].split(","):
                a, v = [s.strip() for s in part.split("=")]
                item[a] = values[v]

    def put_item(self, TableName, Item, ConditionExpression=None):
        if Item["pk"]["S"] in self.items:
            raise CCF()
        self.items[Item["pk"]["S"]] = dict(Item)

    def get_item(self, TableName, Key, ConsistentRead=False):
        item = self.items.get(Key["pk"]["S"])
        return {"Item": dict(item)} if item else {}

    def scan(self, TableName, FilterExpression, ExpressionAttributeNames, ExpressionAttributeValues, **kw):
        return {"Items": [dict(i) for k, i in self.items.items()
                          if k.startswith("lease#") and i.get("state", {}).get("S") == "active"]}

    def n(self, pk, attr):
        item = self.items.get(pk, {})
        return self._val(item[attr]) if attr in item else 0


class FakeRunCloud:
    def __init__(self):
        self.calls = []
        self.sessions = {"other-1": {"id": "other-1"}}
        self.next = 0

    def __call__(self, method, url, headers, body, timeout):
        assert headers["Authorization"] == "Bearer real-key", headers
        path = url[len("https://api.run.cloud"):]
        self.calls.append((method, path, json.loads(body) if body else None))
        if method == "POST" and path == "/run-cloud/ios":
            self.next += 1
            sid = "sess-%d" % self.next
            self.sessions[sid] = {"id": sid}
            return 201, {"Content-Type": "application/json"}, json.dumps({"id": sid, "status": "active"}).encode()
        if method == "GET" and path == "/run-cloud/ios":
            return 200, {"Content-Type": "application/json"}, json.dumps({"sessions": list(self.sessions.values()), "nextCursor": "x"}).encode()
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
        B.CONFIG.update(repos=["dolphin-labs-hq/dolphin-labs"], audience="run-cloud-broker")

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

    def test_a_signature_from_another_key_is_refused(self):
        h = b64u(json.dumps({"alg": "RS256", "kid": "k1"}).encode())
        p = b64u(json.dumps({"iss": B.ISSUER, "aud": "run-cloud-broker", "exp": NOW + 60,
                             "repository": "dolphin-labs-hq/dolphin-labs"}).encode())
        with self.assertRaises(B.HttpError):
            verify("%s.%s.%s" % (h, p, b64u(sign(("%s.%s" % (h, p)).encode(), d=D + 2))), NOW)


class LeaseTests(unittest.TestCase):
    def setUp(self):
        B.CONFIG.update(repos=["dolphin-labs-hq/dolphin-labs"], max_lease=30, max_total=55, max_active_repo=2,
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

    def test_the_sweep_ends_expired_leases(self):
        lease = self.w.lease(minutes=10)
        self.w.http("POST", "/run-cloud/ios", lease["token"], {})
        self.assertEqual(B.sweep(self.w.store, B.RunCloud("real-key", self.w.rc, "https://api.run.cloud"), NOW + 300, print)["ended"], 0)
        self.assertEqual(B.sweep(self.w.store, B.RunCloud("real-key", self.w.rc, "https://api.run.cloud"), NOW + 601, lambda r: None)["ended"], 1)
        self.assertEqual(list(self.w.rc.sessions), ["other-1"])
        self.assertEqual(self.w.db.n("active#dolphin-labs-hq/dolphin-labs", "n"), 0)
        self.w.now = NOW + 601
        self.assertEqual(self.w.http("POST", "/run-cloud/ios/sess-1/interactions", lease["token"], {})[0], 410)


class ProxyTests(unittest.TestCase):
    def setUp(self):
        B.CONFIG.update(repos=["dolphin-labs-hq/dolphin-labs"], max_lease=30, max_total=55, max_active_repo=3,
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
        self.assertEqual(self.w.http("PATCH", "/run-cloud/ios/sess-1/tags", self.tok, {"tags": {"keep": "true"}})[0], 403)
        self.assertEqual(self.w.http("DELETE", "/run-cloud/ios/other-1", self.tok)[0], 403)

    def test_everything_else_is_refused(self):
        for method, path in (("GET", "/run-cloud/sandboxes"), ("POST", "/run-cloud/boxes"), ("GET", "/run-cloud/usage"),
                             ("DELETE", "/run-cloud/api-keys/self"), ("GET", "/run-cloud/assets"),
                             ("POST", "/run-cloud/android"), ("GET", "/run-cloud/me")):
            with self.subTest(path):
                self.assertEqual(self.w.http(method, path, self.tok, {})[0], 403)
        self.assertEqual(len(self.w.rc.calls), 0)

    def test_asset_upload_paths_pass(self):
        self.assertEqual(self.w.http("POST", "/run-cloud/assets/uploads", self.tok, {"filename": "a.zip"})[0], 200)
        self.assertEqual(self.w.http("POST", "/run-cloud/assets/as_1/finalize", self.tok, {})[0], 200)
        self.assertEqual(self.w.http("GET", "/run-cloud/assets/as_1", self.tok)[0], 200)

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

    def test_the_lease_fits_under_the_reaper(self):
        total = int(re.search(r'variable "run_cloud_broker_max_total_minutes" \{.*?default\s+= (\d+)', TF, re.S).group(1))
        reaper = int(re.search(r'variable "run_cloud_reaper_max_age_minutes" \{.*?default\s+= (\d+)',
                               (ROOT / "run-cloud-reaper.tf").read_text(), re.S).group(1))
        self.assertLess(total, reaper)


if __name__ == "__main__":
    unittest.main(buffer=True)
