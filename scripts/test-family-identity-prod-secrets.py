#!/usr/bin/env python3
"""scripts/family-identity-prod-secrets.sh and the spare key's secret in family-prod-identity.tf: the Worker's two secrets and
the spare are made once, the spare is stored first, and only public halves are shown. Offline, with stand-ins for curl, aws,
gh and terraform; it needs node. Run: python3 -S -B scripts/test-family-identity-prod-secrets.py"""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CODE = "\n".join(line for line in (ROOT / "family-prod-identity.tf").read_text().splitlines() if not line.lstrip().startswith("#"))
SCRIPT = ROOT / "scripts/family-identity-prod-secrets.sh"

ACCOUNT, TOKEN = "a" * 32, "example-api-token"
URL = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}/workers/scripts/family-identity/secrets"
STORE = "family-production/identity-spare-keys"
RUNS = "repos/dolphin-labs-hq/dolphin-labs/actions/workflows/deploy-family-identity-prod.yml/runs"
STATES = ["requested", "waiting", "pending", "queued", "in_progress"]

# Each stand-in records what it was given in one list, in order, and answers from the test's file.
STAND_IN = f"""#!{sys.executable} -S
import json, os, sys
from pathlib import Path
here = Path(os.environ["STAND_IN"])
tool = Path(sys.argv[0]).name
argv = sys.argv[1:]
n = len(list(here.glob("call-*")))
stdin = "" if tool in ("gh", "terraform") or "describe-secret" in argv else sys.stdin.read()
(here / f"call-{{n:03}}").write_text(json.dumps({{"tool": tool, "argv": argv, "stdin": stdin, "env": dict(os.environ)}}))
answers = json.loads((here / "answers").read_text())
if tool == "terraform":
    assert argv[:2] == ["output", "-raw"]
    value = answers["terraform"].get(argv[2])
    if value is None:
        sys.exit(1)
    sys.stdout.write(value)
    sys.exit(0)
if tool == "gh":
    key = "gh-since" if "--paginate" in argv else "gh-state"
elif tool == "aws":
    key = "describe" if "describe-secret" in argv else "store"
else:
    key = "list" if 'request = "PUT"' not in stdin else "put"
asked = [json.loads(p.read_text()) for p in sorted(here.glob("call-*"))]
def kind(c):
    if c["tool"] == "gh":
        return "gh-since" if "--paginate" in c["argv"] else "gh-state"
    if c["tool"] == "aws":
        return "describe" if "describe-secret" in c["argv"] else "store"
    if c["tool"] == "curl":
        return "list" if 'request = "PUT"' not in c["stdin"] else "put"
before = sum(kind(c) == key for c in asked) - 1
status, body = answers[key][min(before, len(answers[key]) - 1)]
if body == "NAME":
    name = "COPIES_SIGNING_KEY" if "COPIES_SIGNING_KEY" in stdin else "APP_TOKEN_KEY"
    body = json.dumps({{"success": True, "errors": [], "result": {{"name": name, "type": "secret_text"}}}})
sys.stdout.write(body)
sys.exit(status)
"""


def ok(result):
    return [0, json.dumps({"success": True, "errors": [], "result": result})]


ANSWERS = {
    "terraform": {"family_prod_identity_deploy_token": TOKEN, "family_prod_identity_account_id": ACCOUNT},
    "gh-state": [[0, "0\n"]],
    "gh-since": [[0, ""]],
    "list": [ok([{"name": "AWS_FEDERATION_SIGNING_KEYS", "type": "secret_text"}])],
    "describe": [[0, "0\n"]],
    "store": [[0, STORE + "\n"]],
    "put": [[0, "NAME"]],
}


def settings(stdin):
    """curl's config as the script writes it: `name = "value"` lines."""
    found = {}
    for line in stdin.splitlines():
        name, value = re.fullmatch(r'([\w-]+) = "((?:[^"\\]|\\.)*)"', line).groups()
        found.setdefault(name, []).append(re.sub(r"\\(.)", r"\1", value))
    return found


def is_put(call):
    return call["tool"] == "curl" and 'request = "PUT"' in call["stdin"]


def is_store(call):
    return call["tool"] == "aws" and "put-secret-value" in call["argv"]


def public(seed):
    """The Ed25519 public key of a seed, by node: what the Worker derives."""
    program = """const c=require("node:crypto");const k=c.createPrivateKey({key:Buffer.from("302e020100300506032b657004220420"+
      require("node:fs").readFileSync(0,"utf8"),"hex"),format:"der",type:"pkcs8"});
      process.stdout.write(Buffer.from(c.createPublicKey(k).export({format:"jwk"}).x,"base64url").toString("hex"))"""
    return subprocess.run(["node", "-e", program], input=seed, capture_output=True, text=True, check=True, timeout=120).stdout


class Script(unittest.TestCase):
    def run_script(self, env=None, args=(), **answers):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "bin").mkdir()
            (tmp / "cwd").mkdir()
            for tool in ("curl", "aws", "gh", "terraform"):
                (tmp / "bin" / tool).write_text(STAND_IN)
                (tmp / "bin" / tool).chmod(0o755)
            (tmp / "answers").write_text(json.dumps({**ANSWERS, **{k.replace("_", "-"): v for k, v in answers.items()}}))
            environment = {"PATH": f"{tmp / 'bin'}:{Path(shutil.which('node')).parent}:/usr/bin:/bin", "HOME": str(tmp / "cwd"),
                           "TMPDIR": str(tmp / "cwd"), "STAND_IN": str(tmp)}
            environment.update(env or {})
            done = subprocess.run(["bash", "-x", str(SCRIPT), *args], cwd=tmp / "cwd", env=environment, capture_output=True, text=True, timeout=120)
            calls = [json.loads(p.read_text()) for p in sorted(tmp.glob("call-*"))]
            self.assertEqual(list((tmp / "cwd").iterdir()), [], "the script wrote a file")
            return done, calls

    def made(self, calls):
        """The three private keys, from where each went."""
        sent = {}
        for call in filter(is_put, calls):
            body = json.loads(settings(call["stdin"])["data-raw"][0])
            self.assertEqual((list(body), body["type"]), (["name", "text", "type"], "secret_text"))
            sent[body["name"]] = body["text"]
        (store,) = filter(is_store, calls)
        spare = json.loads(store["stdin"])
        self.assertEqual(list(spare), ["next"])
        (sent["spare"],) = spare["next"]
        return sent

    def nothing_made(self, calls, why):
        self.assertEqual([c["argv"] for c in calls if is_put(c) or is_store(c)], [], why)

    def test_the_two_secrets_and_the_spare_are_made_and_only_public_halves_are_shown(self):
        done, calls = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr)
        keys = self.made(calls)
        self.assertEqual(list(keys), ["APP_TOKEN_KEY", "COPIES_SIGNING_KEY", "spare"])
        app = re.fullmatch(r"(family-prod-\d{4}-\d{2}-\d{2}):([0-9a-f]{64}):([0-9a-f]{64})", keys["APP_TOKEN_KEY"])
        copies = re.fullmatch(r"family-prod-copies-1:([0-9a-f]{64})", keys["COPIES_SIGNING_KEY"])
        spare = re.fullmatch(r"family-prod-copies-2:([0-9a-f]{64})", keys["spare"])
        self.assertTrue(app and copies and spare)
        self.assertEqual(app[3], public(app[2]))
        for half in (f"{app[1]}:{app[3]}", f"family-prod-copies-1:{public(copies[1])}", f"family-prod-copies-2:{public(spare[1])}"):
            self.assertIn(half, done.stdout)
        seeds = [app[2], copies[1], spare[1]]
        self.assertEqual(len(set(seeds)), 3)
        for seed in seeds:
            self.assertNotIn(seed, done.stdout + done.stderr + json.dumps([[c["argv"], c["env"]] for c in calls]))
            self.assertEqual(sum(seed in c["stdin"] for c in calls), 1, "a private key went to more than one place")
        # new keys each time
        _, again = self.run_script()
        self.assertFalse(set(self.made(again).values()) & set(keys.values()))

    def test_the_calls(self):
        done, calls = self.run_script(env={"CLOUDFLARE_API_TOKEN": "another-token", "app_key": "x", "copies_key": "x", "spare_key": "x", "token": "x", "drawn": "x"})
        self.assertEqual(done.returncode, 0, done.stderr)
        keys = self.made(calls)
        for call in calls:
            for name in ("app_key", "copies_key", "spare_key", "token", "drawn", "CLOUDFLARE_API_TOKEN"):
                self.assertNotIn(name, call["env"], call["tool"])
            self.assertNotIn(TOKEN, json.dumps([call["argv"], call["env"]]))
        self.assertNotIn(TOKEN, done.stdout + done.stderr)
        curls = [c for c in calls if c["tool"] == "curl"]
        for call in curls:
            self.assertEqual(call["argv"], ["-q", "--proto", "=https", "--max-time", "30", "--silent", "--show-error", "--config", "-", URL])
            self.assertEqual(settings(call["stdin"])["header"][0], f"Authorization: Bearer {TOKEN}")
        describe, store = [c["argv"] for c in calls if c["tool"] == "aws"]
        self.assertEqual(describe, ["secretsmanager", "describe-secret", "--region", "us-west-1", "--secret-id", STORE,
                                    "--query", "length(keys(VersionIdsToStages || `{}`))", "--output", "text"])
        self.assertEqual(store, ["secretsmanager", "put-secret-value", "--region", "us-west-1", "--secret-id", STORE,
                                 "--client-request-token", "family-production-identity-spare-keys-first",
                                 "--secret-string", "file:///dev/stdin", "--query", "Name", "--output", "text"])
        self.assertTrue(32 <= len("family-production-identity-spare-keys-first") <= 64)
        # the spare is stored before the Worker is given anything
        order = [("store" if is_store(c) else "put") for c in calls if is_store(c) or is_put(c)]
        self.assertEqual(order, ["store", "put", "put"])
        asked = [c["argv"] for c in calls if c["tool"] == "gh"]
        by_state = [["api", f"{RUNS}?status={s}&per_page=1", "--jq", ".total_count"] for s in STATES]
        self.assertEqual((asked[:5], asked[6:]), (by_state, by_state))
        self.assertEqual(asked[5][:4], ["api", f"{RUNS}?per_page=100", "--paginate", "--jq"])
        self.assertRegex(asked[5][4], r'select\(\.updated_at >= "\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ"\)')
        self.assertEqual(len(keys), 3)

    def test_a_release_that_is_going_on_or_cannot_be_seen_stops_it_before_anything(self):
        for state in range(len(STATES)):
            for answer in ([0, "1\n"], [1, ""], [0, ""], [1, "0\n"]):
                done, calls = self.run_script(gh_state=[[0, "0\n"]] * state + [answer])
                self.assertEqual(done.returncode, 1, (state, answer))
                self.assertIn("nothing was made", done.stderr)
                self.assertEqual({c["tool"] for c in calls}, {"gh"}, (state, answer))

    def test_a_release_meanwhile_is_not_called_done(self):
        for answers in ({"gh_since": [[0, "123\n"]]}, {"gh_since": [[1, ""]]}, {"gh_state": [[0, "0\n"]] * 5 + [[0, "1\n"]]}):
            done, _ = self.run_script(**answers)
            self.assertEqual(done.returncode, 1, answers)
            self.assertIn("a release ran meanwhile", done.stderr)
            self.assertIn("run this again", done.stderr)
            self.assertNotIn("family-prod-", done.stdout)

    def test_either_secret_on_the_worker_stops_it(self):
        for name in ("APP_TOKEN_KEY", "COPIES_SIGNING_KEY"):
            done, calls = self.run_script(list=[ok([{"name": name, "type": "secret_text"}])])
            self.assertEqual(done.returncode, 1, name)
            self.assertIn(f"already has {name}", done.stderr)
            self.nothing_made(calls, name)

    def test_a_worker_that_cannot_be_read_stops_it(self):
        for answer in ([7, ""], [28, ANSWERS["list"][0][1]], [0, ""], [0, "<html>"], [0, "null"], [0, json.dumps({"result": []})],
                       [0, json.dumps({"success": False, "errors": [{"code": 10007}], "result": []})],
                       ok(None), ok({}), ok([{"type": "secret_text"}]), ok([None])):
            done, calls = self.run_script(list=[answer])
            self.assertEqual(done.returncode, 1, answer)
            self.assertIn("nothing was made", done.stderr, answer)
            self.nothing_made(calls, answer)

    def test_a_store_that_has_a_value_or_cannot_be_read_stops_it(self):
        for answer in ([0, "1\n"], [0, "2\n"], [0, ""], [0, "None\n"], [254, ""], [254, "0\n"]):
            done, calls = self.run_script(describe=[answer])
            self.assertEqual(done.returncode, 1, answer)
            self.assertIn("nothing was made", done.stderr, answer)
            self.nothing_made(calls, answer)

    def test_a_spare_that_is_not_stored_leaves_the_worker_alone(self):
        done, calls = self.run_script(store=[[254, ""]])
        self.assertEqual(done.returncode, 1)
        self.assertIn("nothing was put into the Worker", done.stderr)
        self.assertEqual([c for c in calls if is_put(c)], [])

    def test_a_put_that_is_not_plainly_done_is_not_called_done(self):
        good = [0, "NAME"]
        for answer in ([7, ""], [28, ""], [0, ""], [0, json.dumps({"success": False, "errors": [{"code": 10000}]})], ok([]), ok(None), ok({"name": "OTHER"})):
            for first in ([answer], [good, answer]):
                done, calls = self.run_script(put=first)
                self.assertEqual(done.returncode, 1, answer)
                self.assertIn("may or may not have", done.stderr, answer)
                self.assertNotIn("now has", done.stdout, answer)
                self.assertEqual(sum(map(is_put, calls)), len(first), answer)

    def test_without_a_token_of_terraforms_or_with_an_argument_nothing_is_made(self):
        good = ANSWERS["terraform"]
        for held in ({}, {**good, "family_prod_identity_deploy_token": ""}, {**good, "family_prod_identity_account_id": "../x"},
                     {**good, "family_prod_identity_deploy_token": 'a"\nurl = "x'}):
            done, calls = self.run_script(terraform=held)
            self.assertEqual(done.returncode, 1, held)
            self.assertEqual({c["tool"] for c in calls} - {"gh", "terraform"}, set(), held)
        done, calls = self.run_script(args=("anew",))
        self.assertEqual((done.returncode, calls), (2, []))


class SpareStore(unittest.TestCase):
    def block(self, kind):
        return re.search(r'^resource "%s" "family_prod_identity_spare_keys" \{\n(.*?)^\}' % kind, CODE, re.M | re.S)[1]

    def test_it_is_made_empty_under_the_name_the_script_writes_and_stays(self):
        secret = self.block("aws_secretsmanager_secret")
        self.assertIn(f'= "{STORE}"\n', secret)
        self.assertIn(f"STORE={STORE}\n", SCRIPT.read_text())
        self.assertRegex(secret, r"prevent_destroy = true\n")
        self.assertNotIn("aws_secretsmanager_secret_version", CODE)

    def test_only_administration_reads_it(self):
        policy = self.block("aws_secretsmanager_secret_policy")
        self.assertRegex(policy, r"secret_arn\s+= aws_secretsmanager_secret\.family_prod_identity_spare_keys\[0\]\.arn\n")
        self.assertRegex(policy, r"block_public_policy = true\n")
        self.assertEqual(re.findall(r'Effect\s+= "(\w+)"', policy), ["Deny"])
        self.assertRegex(policy, r'Principal = "\*"\n')
        self.assertIn('Action    = ["secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue"]\n', policy)
        self.assertIn('Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }\n', policy)


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
