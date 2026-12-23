#!/usr/bin/env python3
"""The key by which Family's staging website tells the API who its visitor is: its container is behind a switch that is off, and
scripts/family-visitor-key.sh, run here for real against stand-ins that keep what they are given, gives both sides the same key, the
API first, and shows it to nobody."""
import json
import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "workers-stage-secrets.tf").read_text()
SCRIPT = ROOT / "scripts" / "family-visitor-key.sh"

# Every call goes to one log, in order; each secret keeps its versions, newest last, in a file of its own.
AWS = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
here, args = Path(os.environ["HERE"]), sys.argv[1:]
who = os.environ.get("AWS_ACCESS_KEY_ID", "-") + "/" + os.environ.get("AWS_PROFILE", "-")
open(here / "log", "a").write("aws %s %s\n" % (who, " ".join(args)))
if args[:2] == ["sts", "assume-role"]:
    if os.environ.get("NO_SESSION"): sys.exit("An error occurred (AccessDenied)")
    print("ASIAFAMILY\tfake-secret\tfake-token"); sys.exit(0)
name = args[args.index("--secret-id") + 1]
if name == "cloudflare-workers-deploy-token": print("cfat_fake"); sys.exit(0)
f = here / name.replace("/", "_")
kept = json.loads(f.read_text()) if f.exists() else []
if args[1] == "put-secret-value":
    if os.environ.get("NO_PUT") == name: sys.exit("An error occurred (ResourceNotFoundException)")
    kept.append(sys.stdin.read()); f.write_text(json.dumps(kept)); print(name); sys.exit(0)
if os.environ.get("DENIED"): sys.exit("An error occurred (AccessDeniedException)")
back = 2 if "AWSPREVIOUS" in args else 1
if len(kept) < back: sys.exit("An error occurred (ResourceNotFoundException)")
print(kept[-back])
'''
NPX = r'''#!/usr/bin/env python3
import os, sys
from pathlib import Path
here = Path(os.environ["HERE"])
open(here / "log", "a").write("npx " + " ".join(sys.argv[1:]) + "\n")
(here / "worker").write_text(sys.stdin.read())
print("Successfully created secret for key: FAMILY_VISITOR_KEY")
'''
TERRAFORM = '#!/bin/sh\necho "terraform $*" >> "$HERE/log"\necho "{\\"account_id\\":\\"${ACCOUNT-000000000000}\\"}"\n'


class Script(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.here = Path(held.name)
        for name, body in (("aws", AWS), ("npx", NPX), ("terraform", TERRAFORM)):
            (self.here / name).write_text(body)
            (self.here / name).chmod(0o700 | stat.S_IEXEC)

    def run_it(self, *args, **more):
        env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
        env.update(HERE=str(self.here), PATH="%s:%s" % (self.here, os.environ["PATH"]), AWS_PROFILE="example-profile", FAMILY_VISITOR_WAIT="0", **more)
        r = subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=env, timeout=60)
        self.said = r.stdout + r.stderr
        return r.returncode

    def versions(self, name):
        f = self.here / name.replace("/", "_")
        return [json.loads(v) for v in json.loads(f.read_text())] if f.exists() else []

    record = property(lambda self: [v["FAMILY_VISITOR_KEY"] for v in self.versions("workers-stage/family")])
    api = property(lambda self: [v["FAMILY_VISITOR_KEYS"] for v in self.versions("constellation/nonprod/family-visitor")])
    log = property(lambda self: (self.here / "log").read_text() if (self.here / "log").exists() else "")

    def worker(self):
        f = self.here / "worker"
        return json.loads(f.read_text()) if f.exists() else None

    def nobody_saw(self):
        self.assertNotRegex(self.said + self.log, r"[0-9a-f]{64}")

    def test_the_first_load_makes_one_key_and_a_second_gives_the_same(self):
        self.assertEqual(self.run_it("load"), 0, getattr(self, "said", ""))
        key, = self.record
        self.assertRegex(key, r"^[0-9a-f]{64}$")
        self.assertEqual((self.api, self.worker()), ([key], {"FAMILY_VISITOR_KEY": key}))
        self.nobody_saw()
        self.assertEqual(self.run_it("load"), 0, self.said)
        self.assertEqual((self.record, self.api, self.worker()), ([key], [key, key], {"FAMILY_VISITOR_KEY": key}))
        self.assertIn("secret bulk --name family-stage", self.log)

    def test_the_api_is_written_in_familys_account_and_the_rest_here(self):
        self.run_it("load")
        puts = [l for l in self.log.splitlines() if "put-secret-value" in l]
        self.assertEqual([(l.split()[1], re.search(r"--secret-id (\S+)", l)[1]) for l in puts],
                         [("-/example-profile", "workers-stage/family"), ("ASIAFAMILY/-", "constellation/nonprod/family-visitor")])
        self.assertIn("arn:aws:iam::000000000000:role/OrganizationAccountAccessRole", self.log)

    def test_a_change_gives_the_api_both_before_the_worker_signs_with_the_new_one(self):
        self.run_it("load")
        (self.here / "log").unlink()
        self.assertEqual(self.run_it("change"), 0, self.said)
        old, new = self.record
        self.assertNotEqual(old, new)
        self.assertEqual((self.api[-1], self.worker()), (f"{new},{old}", {"FAMILY_VISITOR_KEY": new}))
        self.assertLess(self.log.index("constellation/nonprod/family-visitor"), self.log.index("npx "))
        self.nobody_saw()
        self.assertEqual(self.run_it("load"), 0, self.said)  # and then the old one is gone
        self.assertEqual((self.record, self.api[-1], self.worker()), ([old, new], new, {"FAMILY_VISITOR_KEY": new}))

    def test_a_key_that_cannot_be_read_is_never_replaced(self):
        self.run_it("load")
        for mode in ("load", "change"):
            self.assertNotEqual(self.run_it(mode, DENIED="1"), 0)
            self.assertIn("AccessDeniedException", self.said)
        self.assertEqual((len(self.record), len(self.api)), (1, 1))

    def test_nothing_goes_to_the_worker_when_the_api_did_not_get_it_and_load_goes_on_from_there(self):
        for why in ({"NO_SESSION": "1"}, {"NO_PUT": "constellation/nonprod/family-visitor"}, {"ACCOUNT": "null"}):
            self.assertNotEqual(self.run_it("load", **why), 0, why)
            self.assertEqual((self.api, self.worker()), ([], None), why)
            self.nobody_saw()
        self.assertEqual(len(self.record), 1)  # the key is made once, however often it is tried
        self.assertEqual(self.run_it("load"), 0, self.said)
        self.assertEqual(self.api, self.record)

    def test_what_is_not_a_key_is_given_to_nobody(self):
        for bad in ("short", "a" * 64 + "," + "b" * 64, "A" * 64):
            (self.here / "workers-stage_family").write_text(json.dumps([json.dumps({"FAMILY_VISITOR_KEY": bad})]))
            self.assertNotEqual(self.run_it("load"), 0, bad)
            self.assertEqual((self.api, self.worker()), ([], None), bad)
            self.assertNotIn(bad, self.said)

    def test_a_change_needs_a_key_to_change_and_there_are_two_words(self):
        for args in (("change",), (), ("make",), ("load", "change")):
            self.assertNotEqual(self.run_it(*args), 0, args)
        self.assertEqual((self.record, self.api, self.worker()), ([], [], None))


class Loader(unittest.TestCase):
    setUp, versions = Script.setUp, Script.versions

    def test_the_worker_takes_the_one_key_and_nothing_else(self):
        key = "ab" * 32
        for held, good in (({"FAMILY_VISITOR_KEY": key}, True), ({"FAMILY_VISITOR_KEY": f"{key},{key}"}, False),
                           ({"FAMILY_VISITOR_KEYS": key}, False), ({"FAMILY_VISITOR_KEY": key, "FAMILY_API_ORIGIN": "x"}, False)):
            (self.here / "workers-stage_family").write_text(json.dumps([json.dumps(held)]))
            (self.here / "worker").unlink(missing_ok=True)
            env = dict(os.environ, HERE=str(self.here), PATH="%s:%s" % (self.here, os.environ["PATH"]))
            r = subprocess.run(["bash", str(ROOT / "scripts/workers-stage-secrets.sh"), "family"], capture_output=True, text=True, env=env, timeout=60)
            self.assertEqual((r.returncode == 0, (self.here / "worker").exists()), (good, good), r.stderr)
            self.assertNotIn(key, r.stdout + r.stderr)


class Off(unittest.TestCase):
    def containers(self, text):
        body = re.search(r"^locals \{\n.*?^\}", text, re.M | re.S)[0]
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "main.tf").write_text(body)
            out = subprocess.run(["terraform", "console", "-no-color"], input="jsonencode(local.workers_stage_secret_containers)\n",
                                 capture_output=True, text=True, cwd=tmp, check=True, timeout=60)
        return json.loads(json.loads(out.stdout))

    def test_the_container_comes_with_the_switch_which_is_off(self):
        self.assertEqual(len(re.findall(r"family_visitor_key_enabled\s+= false\n", TF)), 1)
        self.assertNotIn("family", self.containers(TF))
        on = self.containers(re.sub(r"(family_visitor_key_enabled\s+= )false", r"\1true", TF))
        self.assertEqual(sorted(set(on) - set(self.containers(TF))), ["family"])
        self.assertEqual(TF.count("for_each = local.workers_stage_secret_containers"), 2)  # the container, and who may read it


if __name__ == "__main__":
    unittest.main(buffer=True)
