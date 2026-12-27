#!/usr/bin/env python3
"""Family's production website (family-web-production.tf, family-stage-public.tf): off, the name before the login comes
off, and a policy always attached. Offline; that Cloudflare does it is looked at from outside after each step
(dolphin-labs apps/family/web/scripts/production-look.mjs).

Run from the repo root:  python3 -S -B scripts/test-family-web-production.py
"""
from pathlib import Path
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def code(name):
    return "\n".join(l for l in (ROOT / name).read_text().splitlines() if not l.lstrip().startswith("#"))


WEB, PAGES = code("family-web-production.tf"), code("family-stage-public.tf")


class WebTests(unittest.TestCase):
    def test_trial_and_named_are_on(self):
        for switch in ("trial", "named"):
            self.assertRegex(WEB, r"family_web_production_%s\s+= true\n" % switch)
        for switch in ("open", "visitor_keys"):
            self.assertRegex(WEB, r"family_web_production_%s\s+= false\n" % switch)

    def test_the_trials_name_alone_takes_the_agents_pass_and_only_until_the_real_name(self):
        app = re.search(r'^resource "cloudflare_zero_trust_access_application" "family_web_trial" \{\n(.*?)^\}', WEB, re.M | re.S)[1]
        self.assertIn("local.family_web_production_trial && !local.family_web_production_named ? 1 : 0", app)
        self.assertEqual(set(re.findall(r'"([a-z.-]+\.dev)"', app)), {"family-try.dolphin-labs.dev"})
        self.assertEqual(re.findall(r"cloudflare_zero_trust_access_policy\.(\w+)", app), ["dolphin_allowed", "workers_stage_agents"])
        # No policy and no pass of its own, so nothing here lets everybody by.
        self.assertNotRegex(WEB, r'resource "cloudflare_zero_trust_access_(policy|service_token)"')

    def test_the_name_is_taken_by_a_route_so_the_custom_domain_is_never_replaced(self):
        route = re.search(r'^resource "cloudflare_workers_route" "family_web" \{\n(.*?)^\}', WEB, re.M | re.S)[1]
        self.assertIn("local.family_web_production_named ? 1 : 0", route)
        self.assertIn('contains(keys(local.family_stage_public_digests), "about")', route)
        domain = re.search(r'^resource "cloudflare_workers_custom_domain" "family_stage_public" \{\n(.*?)^\}',
                           PAGES, re.M | re.S)[1]
        self.assertNotIn("family_web", domain)

    def test_open_needs_the_name_the_visitor_keys_and_the_limit_and_a_policy_is_always_there(self):
        app = re.search(r'^resource "cloudflare_zero_trust_access_application" "family_stage_public_host" \{\n(.*?)^\}',
                        PAGES, re.M | re.S)[1]
        for needed in ("family_web_production_named", "family_web_production_visitor_keys", "family_production_public_enabled"):
            self.assertIn("local.%s" % needed, app.split("precondition")[1])
        closed = app.split("] : [")[1]
        for policy in ("cc_games_allowed", "cc_games_service", "workers_stage_agents"):
            self.assertIn(policy, closed)
        self.assertIn("family_stage_public_pages", app.split("] : [")[0])


KEYS = ROOT / "scripts/family-prod-visitor-keys.sh"
STAND_INS = {
    "gh": 'print(os.environ["RUNNING"])',
    "terraform": 'print({"family_prod_identity_account_id": "0" * 32, "family_prod_identity_deploy_token": "example-key-service-token"}[a[-1]])',
    "aws": """
if a[0] == "ssm": print(json.dumps({"account_id": "000000000000"}))
elif a[0] == "sts": print(os.environ["SESSION"])
elif a[1] == "get-secret-value": print("example-website-token")
elif a[1] == "put-secret-value": keep("api", {"id": a[a.index("--secret-id") + 1], "session": os.environ["AWS_ACCESS_KEY_ID"], "value": sys.stdin.read()})
""",
    "curl": """
config, worker = sys.stdin.read(), a[-1].split("/")[-2]
body = re.search(r"^data-raw = (.*)$", config, re.M)
sent = json.loads(json.loads(body[1])) if body else {}
if os.environ["REFUSE"] in (worker, sent.get("name")): print(json.dumps({"success": False}))
else:
    if sent: keep("worker", {"worker": worker, "token": re.search("Bearer ([a-z-]+)", config)[1], **sent})
    print(json.dumps({"success": True, "result": sent and {"name": sent["name"]}}))
""",
}


class VisitorKeys(unittest.TestCase):
    """scripts/family-prod-visitor-keys.sh, run for real against stand-ins."""

    def run_it(self, *args, **more):
        with tempfile.TemporaryDirectory() as tmp:
            here = Path(tmp)
            for name, text in STAND_INS.items():
                (here / name).write_text(f"""#!{sys.executable}
import json, os, re, sys
a, here = sys.argv[1:], os.environ["STAND_IN"]
def keep(name, what): open(here + "/" + name, "a").write(json.dumps(what) + "\\n")
keep("argv", a)
""" + text)
                (here / name).chmod(0o700)
            env = {"STAND_IN": tmp, "HOME": tmp, "PATH": f"{tmp}:{os.environ['PATH']}", "RUNNING": "0", "REFUSE": "-",
                   "SESSION": "ASIAFAMILY\tfake-secret\tfake-session", **more}
            r = subprocess.run(["bash", "-x", str(KEYS), *args], capture_output=True, text=True, env=env, timeout=60)
            kept = lambda name: [json.loads(l) for l in (here / name).read_text().splitlines()] if (here / name).exists() else []
            return r, kept("api"), kept("worker"), json.dumps(kept("argv"))

    def test_each_key_reaches_its_two_sides_and_is_never_seen(self):
        r, api, worker, argv = self.run_it(sys.executable, "-c", "import os; open(os.environ['STAND_IN'] + '/api', 'a').write('\"' + os.environ['FAMILY_CHECK_KEY'] + '\"')")
        self.assertEqual(r.returncode, 0, r.stderr)
        server, check = api
        self.assertEqual((server["id"], server["session"]), ("constellation/prod/family-visitor", "ASIAFAMILY"))
        towards_api = json.loads(server["value"])["FAMILY_VISITOR_KEYS"]
        got = {(one["worker"], one["name"]): one["text"] for one in worker}
        towards_directory = got[("family-identity", "VISITOR_KEYS")]
        self.assertEqual(got, {("family-identity", "VISITOR_KEYS"): towards_directory, ("family-web", "FAMILY_VISITOR_KEY"): towards_api,
                               ("family-web", "FAMILY_DIRECTORY_VISITOR_KEY"): towards_directory, ("family-web", "FAMILY_CHECK_KEY"): check})
        self.assertEqual({(one["worker"], one["token"], one["type"]) for one in worker},
                         {("family-identity", "example-key-service-token", "secret_text"), ("family-web", "example-website-token", "secret_text")})
        self.assertEqual(len({towards_api, towards_directory, check}), 3)
        for key in (towards_api, towards_directory, check):
            self.assertRegex(key, r"\A[0-9a-f]{64}\Z")
            self.assertNotIn(key, r.stdout + r.stderr + argv)

    def test_nothing_is_stored_unless_every_side_is_there_and_no_release_runs(self):
        for case in (dict(RUNNING="1"), dict(RUNNING=""), dict(SESSION=""), dict(REFUSE="family-web"), dict(REFUSE="family-identity")):
            r, api, worker, _ = self.run_it("touch", "never", **case)
            self.assertEqual((r.returncode, api, worker), (1, [], []), case)

    def test_a_side_that_refuses_is_said_and_the_command_does_not_run(self):
        r, _, _, _ = self.run_it("echo", "looked", REFUSE="FAMILY_VISITOR_KEY")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Run this again", r.stderr)
        self.assertNotIn("looked\n", r.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
