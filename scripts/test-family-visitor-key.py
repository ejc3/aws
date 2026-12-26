#!/usr/bin/env python3
"""The key by which Family's staging website tells the API who its visitor is: its container is behind a switch that is off, and
scripts/family-visitor-key.sh, run here for real against stand-ins that keep what they are given, gives both sides the same key, the
API first, and shows it to nobody."""
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "workers-stage-secrets.tf").read_text()
SCRIPT = ROOT / "scripts" / "family-visitor-key.sh"

# Every call that changes something takes a number, and STOP=n makes the n-th fail. Each secret keeps its versions, newest last. After
# every change the stand-ins look at the one thing that matters: the API knows the key that the Worker signs with.
AWS = r"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
here, args = Path(os.environ["HERE"]), sys.argv[1:]
who = os.environ.get("AWS_ACCESS_KEY_ID", "-") + "/" + os.environ.get("AWS_PROFILE", "-")
open(here / "log", "a").write("aws %s %s\n" % (who, " ".join(args)))
open(here / "seen", "a").write(repr(dict(os.environ)))
if args[:2] == ["sts", "assume-role"]:
    if os.environ.get("NO_SESSION"): sys.exit("An error occurred (AccessDenied)")
    print("ASIAFAMILY\tfake-secret\tfake-token"); sys.exit(0)
if args[0] == "ssm":
    assert args[args.index("--name") + 1] == "/family-staging/visitor-key-change" and args[args.index("--region") + 1] == "us-west-1"
    lock = here / "lock"
    if args[1] == "get-parameter": print(lock.read_text())
    elif args[1] == "delete-parameter":
        if os.environ.get("LOCK_STAYS"): sys.exit("An error occurred (AccessDeniedException)")
        lock.unlink()
    else:
        assert args[1] == "put-parameter" and "--no-overwrite" in args
        if os.environ.get("NO_LOCK"): sys.exit("An error occurred (AccessDeniedException)")
        if lock.exists(): sys.exit("An error occurred (ParameterAlreadyExists)")
        lock.write_text(args[args.index("--value") + 1])
    sys.exit(0)
assert (here / "lock").exists() or os.environ.get("ALONE"), "a key is read or written without the lock"
name = args[args.index("--secret-id") + 1]
if name == "cloudflare-workers-deploy-token": print("cfat_fake"); sys.exit(0)
if name == "workers-stage/family/terraform":  # Terraform's, and always there
    print(os.environ.get("SITE_TOKEN", '{"FAMILY_DIRECTORY_ACCESS_ID": "example.access", "FAMILY_DIRECTORY_ACCESS_SECRET": "example-half"}')); sys.exit(0)
f = here / name.replace("/", "_")
kept = json.loads(f.read_text()) if f.exists() else []
if args[1] == "put-secret-value":
    value = sys.stdin.read()
    exec((here / "changed").read_text())
    token = args[args.index("--client-request-token") + 1] if "--client-request-token" in args else None
    if token and (here / token).exists(): sys.exit("An error occurred (ResourceExistsException)")
    if token: (here / token).touch()
    if name in os.environ.get("MISSING", "").split(","): sys.exit("An error occurred (ResourceNotFoundException)")
    f.write_text(json.dumps(kept + [value])); check(); print(name); sys.exit(0)
if os.environ.get("DENIED") == name: sys.exit("An error occurred (AccessDeniedException)")
if not kept: sys.exit("An error occurred (ResourceNotFoundException)")
print(kept[-1])
"""
NPX = r"""#!/usr/bin/env python3
import os, sys
from pathlib import Path
here = Path(os.environ["HERE"])
open(here / "log", "a").write("npx " + " ".join(sys.argv[1:]) + "\n")
open(here / "seen", "a").write(repr(dict(os.environ)))
value = sys.stdin.read()
exec((here / "changed").read_text())
(here / "worker").write_text(value); check()
print("Successfully created secret for key: FAMILY_VISITOR_KEY")
"""
CHANGED = r"""
import json
n = int((here / "n").read_text()) + 1 if (here / "n").exists() else 1
(here / "n").write_text(str(n))
if os.environ.get("STOP") == str(n): sys.exit("Error: stopped here")
def check():
    api, worker = here / "constellation_nonprod_family-visitor", here / "worker"
    if worker.exists():
        known = json.loads(json.loads(api.read_text())[-1])["FAMILY_VISITOR_KEYS"].split(",") if api.exists() else []
        signs = json.loads(worker.read_text()).get("FAMILY_VISITOR_KEY")
        if signs and signs not in known: (here / "apart").touch()
"""
# What GitHub says of deploys of the website. DEPLOYS has one word for each time the script looks: how many are in the state STATE, or "?" for
# no answer. After those there are none. RUNS is every run there ever was, newest first: how many days ago it was made, and whether it ended just now.
GH = r"""#!/usr/bin/env python3
import datetime, json, os, re, subprocess, sys
from pathlib import Path
here, url = Path(os.environ["HERE"]), sys.argv[2]
open(here / "log", "a").write("gh " + " ".join(sys.argv[1:]) + "\n")
open(here / "seen", "a").write(repr(dict(os.environ)))
if "status=" not in url:
    page, now = int(re.search(r"[?&]page=(\d+)", url)[1]), datetime.datetime.now(datetime.timezone.utc)
    if os.environ.get("SILENT") == str(page): sys.exit("HTTP 502")
    at = lambda days: (now - datetime.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    runs = json.loads(os.environ.get("RUNS", "[]"))[100 * (page - 1):100 * page]
    listed = {"workflow_runs": [{"created_at": at(days), "updated_at": at(-1 if just else days)} for days, just in runs]}
    sys.exit(subprocess.run([os.environ["REAL_JQ"], "-r", sys.argv[sys.argv.index("--jq") + 1]], input=json.dumps(listed), text=True).returncode)
if "status=in_progress" in url: (here / "asked").write_text(str(int((here / "asked").read_text()) + 1 if (here / "asked").exists() else 0))
n, told = int((here / "asked").read_text()), os.environ.get("DEPLOYS", "").split(",")
now = told[n] if n < len(told) and "status=" + os.environ.get("STATE", "in_progress") + "&" in url else ""
if now == "?": sys.exit("HTTP 403: rate limit")
print(now or 0)
"""
TERRAFORM = '#!/bin/sh\necho "terraform $*" >> "$HERE/log"\necho "{\\"account_id\\":\\"${ACCOUNT-000000000000}\\"}"\n'


class Script(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.here = Path(held.name)
        (self.here / "changed").write_text(CHANGED)
        for name, body in (("aws", AWS), ("npx", NPX), ("terraform", TERRAFORM), ("gh", GH), ("sleep", '#!/bin/sh\necho "sleep $*" >> "$HERE/log"\n')):
            (self.here / name).write_text(body)
            (self.here / name).chmod(0o700 | stat.S_IEXEC)
        for name in ("jq", "openssl", "grep", "sed"):  # the real ones, and what they were called with and in which environment
            (self.here / name).write_text('#!/bin/sh\n{ echo "%s $*"; env; } >> "$HERE/seen"\nexec %s "$@"\n' % (name, shutil.which(name)))
            (self.here / name).chmod(0o700)
        for name in ("home", "tmp"):
            (self.here / name).mkdir()

    def environment(self, **more):
        # Nothing of the environment this test runs in: the stand-ins write theirs down, and a test's words may end in a public log.
        return {"HERE": str(self.here), "PATH": "%s:%s" % (self.here, os.environ["PATH"]), "AWS_PROFILE": "example-profile",
                "HOME": str(self.here / "home"), "TMPDIR": str(self.here / "tmp"), "REAL_JQ": shutil.which("jq"), **more}

    def run_it(self, *args, **more):
        for name in ("log", "n", "seen", "asked"):
            (self.here / name).unlink(missing_ok=True)
        r = subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=self.environment(**more), timeout=60)
        self.said = r.stdout + r.stderr
        self.log = (self.here / "log").read_text() if (self.here / "log").exists() else ""
        # nobody ever sees one: not in what it says, an argument, a file it leaves, or the environment of a program recorded here. (The
        # loader hands it to a python3 of its own that way, as for every site.)
        seen = (self.here / "seen").read_text() if (self.here / "seen").exists() else ""
        held = self.versions("workers-stage/family") + self.versions("constellation/nonprod/family-visitor")
        keys = {k for each in held for v in each.values() for k in v.strip().split(",") if k}
        self.assertFalse([1 for k in keys if k in self.said + self.log + seen], "a key was seen")  # and this doesn't say which, or where
        self.assertEqual([f for d in ("home", "tmp") for f in (self.here / d).iterdir()], [])
        self.assertFalse((self.here / "apart").exists(), "the Worker signed with a key that the API doesn't know")
        self.assertEqual((self.here / "lock").exists(), "LOCK_STAYS" in more or "HELD" in more, "the lock goes with the run, however it ends")
        self.assertEqual(r.returncode == 0, "both sides were given the same key" in self.said, self.said)
        return r.returncode

    def versions(self, name):
        f = self.here / name.replace("/", "_")
        return [json.loads(v) for v in json.loads(f.read_text())] if f.exists() else []

    record = property(lambda self: [v["FAMILY_VISITOR_KEY"] for v in self.versions("workers-stage/family")])
    api = property(lambda self: [v["FAMILY_VISITOR_KEYS"] for v in self.versions("constellation/nonprod/family-visitor")])

    def worker(self):
        f = self.here / "worker"
        return json.loads(f.read_text())["FAMILY_VISITOR_KEY"] if f.exists() else None

    def write(self, name, value):
        (self.here / name.replace("/", "_")).write_text(json.dumps([json.dumps(value)]))

    def test_the_first_load_makes_one_key_and_a_second_gives_the_same(self):
        self.assertEqual(self.run_it("load"), 0, self.said)
        key, = self.record
        self.assertRegex(key, r"^[0-9a-f]{64}$")
        self.assertEqual((self.api, self.worker()), ([key], key))
        self.assertIn("secret bulk --name family-stage", self.log)
        (self.here / "worker").unlink()  # as if the Worker were made again
        self.assertEqual(self.run_it("load"), 0, self.said)
        self.assertEqual((self.record, self.api, self.worker()), ([key], [key], key))
        self.assertNotIn("sleep", self.log)

    def test_the_api_is_written_in_familys_account_and_the_rest_here(self):
        self.run_it("load")
        puts = [l for l in self.log.splitlines() if "put-secret-value" in l]
        self.assertEqual([(l.split()[1], re.search(r"--secret-id (\S+)", l)[1]) for l in puts],
                         [("-/example-profile", "workers-stage/family"), ("ASIAFAMILY/-", "constellation/nonprod/family-visitor")])
        self.assertIn("arn:aws:iam::000000000000:role/OrganizationAccountAccessRole", self.log)
        for line in self.log.splitlines():
            if "secretsmanager" in line:
                self.assertIn("--region us-west-1", line)

    def test_a_change_gives_the_api_both_then_the_worker_the_new_one_then_ends_the_old(self):
        self.run_it("load")
        self.assertEqual(self.run_it("change"), 0, self.said)
        old, new = self.record
        self.assertNotEqual(old, new)
        self.assertEqual((self.api, self.worker()), ([old, f"{new},{old}", new], new))
        steps = [l.split()[0] if not l.startswith("aws") else "api" for l in self.log.splitlines()
                 if l.startswith(("npx", "sleep")) or ("put-secret-value" in l and "family-visitor" in l)]
        self.assertEqual(steps, ["api", "sleep", "npx", "sleep", "api"])
        self.assertIn("sleep 60\n", self.log)

    def test_stopped_anywhere_either_word_finishes_it(self):
        for first, steps in (("load", 3), ("change", 4)):
            for stop in range(1, steps + 1):
                for then in ("load", "change"):
                    with self.subTest(first=first, stop=stop, then=then):
                        self.setUp()
                        if first == "change":
                            self.run_it("load")
                        self.assertNotEqual(self.run_it(first, STOP=str(stop)), 0)
                        made = len(self.record)
                        if made == 0 and then == "change":
                            self.assertNotEqual(self.run_it(then), 0)  # there is none to change
                            continue
                        known = self.api[-1] if self.api else ""
                        self.assertEqual(self.run_it(then), 0, self.said)
                        self.assertEqual((self.api[-1], self.worker()), (self.record[-1],) * 2)
                        # a change always ends with a key that wasn't there before, and a load makes one only if there is none
                        self.assertEqual(len(self.record), made + (then == "change" or made == 0))
                        if known != self.record[made - 1]:  # the API is given time to read before the Worker signs, also when it had the key
                            self.assertLess(self.log.index("sleep 60"), self.log.index("npx "))

    def test_not_while_the_website_is_deployed(self):
        self.run_it("load")
        before = self.record, self.api, self.worker()
        for state in ("in_progress", "queued", "waiting", "pending", "requested"):
            for told in ("1", "?"):  # there is one at the start, or GitHub doesn't say
                self.assertNotEqual(self.run_it("change", DEPLOYS=told, STATE=state), 0)
                self.assertEqual((self.record, self.api, self.worker()), before)
                self.assertNotIn("npx", self.log)
        # one begins during the first wait: the Worker isn't touched. One runs beside the load: the API keeps the old key
        for told, loaded in (({"DEPLOYS": "0,1"}, False), ({"DEPLOYS": "0,0,1"}, True), ({"RUNS": '[[0, true]]'}, True),
                             ({"RUNS": json.dumps([[(n + 1) / 20, False] for n in range(250)] + [[14, True]] + [[20, False]] * 400)}, True),  # an old one, started again
                             ({"RUNS": json.dumps([[(n + 1) / 20, False] for n in range(250)]), "SILENT": "3"}, True)):
            old = self.worker()
            self.assertNotEqual(self.run_it("change", **told), 0)
            self.assertEqual(self.api[-1], f"{self.record[-1]},{old}")
            self.assertEqual("npx" in self.log, loaded)
            self.assertIn("run load", self.said)
            (self.here / "worker").write_text(json.dumps({"FAMILY_VISITOR_KEY": old}))  # the deploy lost it
            self.assertEqual(self.run_it("load"), 0, self.said)
            self.assertEqual((self.api[-1], self.worker()), (self.record[-1],) * 2)
        self.assertRegex(self.log, r'updated_at >= "20\d\d-\d\d-\d\dT\d\d:\d\d:\d\dZ"')

    def test_ended_deploys_are_read_as_far_back_as_one_can_be_started_again(self):
        self.run_it("load")
        for runs, pages in (([], 1), ([[1, False]] * 100, 2), ([[(n + 1) / 5, False] for n in range(900)], 2), ([[(n + 1) / 10, False] for n in range(900)], 4)):
            self.assertEqual(self.run_it("load", RUNS=json.dumps(runs)), 0, self.said)
            self.assertEqual([int(n) for n in re.findall(r"[?&]page=(\d+)", self.log)], list(range(1, pages + 1)))

    def test_names_the_caller_exported_hand_nothing_on(self):
        script = SCRIPT.read_text()
        names = ("KEY", "KNOWN", "ID", "SECRET", "TOKEN", "JSON", "json", "value")
        self.assertIn("\nunset " + " ".join(sorted(names, key=("ID", "SECRET", "TOKEN", "KEY", "KNOWN", "JSON", "json", "value").index)) + "\n", script)
        self.assertEqual(self.run_it("load", **{name: "x" for name in names}), 0, self.said)
        seen = (self.here / "seen").read_text()
        for name in names:
            self.assertNotRegex(seen, r"(?m)^%s=|'%s': " % (name, name))

    def test_a_container_that_is_not_there(self):
        self.assertNotEqual(self.run_it("load", MISSING="workers-stage/family"), 0)
        self.assertEqual((self.record, self.api, self.worker()), ([], [], None))
        (self.here / "family-staging-visitor-key-first-value").unlink()
        self.assertNotEqual(self.run_it("load", MISSING="constellation/nonprod/family-visitor"), 0)
        self.assertEqual((len(self.record), self.api, self.worker()), (1, [], None))
        self.assertEqual(self.run_it("load"), 0, self.said)
        self.assertEqual((self.api, self.worker()), (self.record, self.record[0]))

    def test_a_record_lost_in_the_middle_of_a_change_is_said(self):
        for known, said in (("ab" * 32 + "," + "cd" * 32, True), ("ab" * 32, False)):
            self.setUp()
            self.write("constellation/nonprod/family-visitor", {"FAMILY_VISITOR_KEYS": known})
            self.assertEqual(self.run_it("load"), 0, self.said)
            self.assertEqual("may share one limit" in self.said, said)
            self.assertEqual((self.api[-1], self.worker()), (self.record[-1],) * 2)

    def test_what_cannot_be_read_or_is_not_a_key_stops_it_before_any_change(self):
        self.run_it("load")
        before = self.record, self.api, self.worker()
        for why in ({"DENIED": "workers-stage/family"}, {"DENIED": "constellation/nonprod/family-visitor"}, {"NO_SESSION": "1"}, {"ACCOUNT": "null"}):
            for mode in ("load", "change"):
                self.assertNotEqual(self.run_it(mode, **why), 0, why)
                self.assertEqual((self.record, self.api, self.worker()), before, why)
        key = before[0][0]
        for name, field, bad in (("workers-stage/family", "FAMILY_VISITOR_KEY", f"{key},{key}"), ("workers-stage/family", "FAMILY_VISITOR_KEY", "short"),
                                 ("workers-stage/family", "FAMILY_VISITOR_KEY", key + "\n"), ("workers-stage/family", "FAMILY_VISITOR_KEY", ""),
                                 ("workers-stage/family", "OTHER", key), ("constellation/nonprod/family-visitor", "FAMILY_VISITOR_KEYS", "A" * 64)):
            self.write("workers-stage/family", {"FAMILY_VISITOR_KEY": key})
            self.write(name, {field: bad})
            for mode in ("load", "change"):
                self.assertNotEqual(self.run_it(mode), 0, bad)
                self.assertNotIn("put-secret-value", self.log)
                self.assertNotIn("npx", self.log)

    def test_two_at_once(self):
        # the second doesn't begin, on whichever machine, and it says where the first one is
        (self.here / "lock").write_text("example-host 2026-12-24T03:00:00Z")
        for mode in ("load", "change"):
            self.assertNotEqual(self.run_it(mode, HELD="1"), 0)
            self.assertIn("example-host 2026-12-24T03:00:00Z", self.said)
            self.assertIn("delete-parameter", self.said)
            self.assertNotIn("secretsmanager", self.log)
        (self.here / "lock").unlink()
        self.assertNotEqual(self.run_it("load", NO_LOCK="1"), 0)
        self.assertNotIn("secretsmanager", self.log)
        self.assertEqual((self.record, self.api, self.worker()), ([], [], None))
        # if somebody took the lock away meanwhile, AWS still takes one first key alone
        (self.here / "family-staging-visitor-key-first-value").touch()
        self.assertNotEqual(self.run_it("load"), 0)
        self.assertEqual((self.record, self.api, self.worker()), ([], [], None))
        # and whoever ends on another key than the recorded one says so
        (self.here / "family-staging-visitor-key-first-value").unlink()
        other = json.dumps([json.dumps({"FAMILY_VISITOR_KEY": "ab" * 32})])
        (self.here / "sleep").write_text("#!/bin/sh\nprintf '%s' '" + other + "' > \"$HERE/workers-stage_family\"\n")
        r = subprocess.run(["bash", str(SCRIPT), "load"], capture_output=True, text=True, env=self.environment(), timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("changed from somewhere else", r.stderr)

    def test_a_lock_that_stays_is_said_and_the_next_run_waits_for_a_person(self):
        self.assertEqual(self.run_it("load", LOCK_STAYS="1"), 0, self.said)
        self.assertIn("the lock is still there: aws ssm delete-parameter", self.said)
        self.assertNotEqual(self.run_it("change", HELD="1"), 0)
        self.assertEqual(len(self.record), 1)

    def test_a_change_needs_a_key_to_change_and_there_are_two_words(self):
        for args in (("change",), (), ("make",), ("load", "change")):
            self.assertNotEqual(self.run_it(*args), 0, args)
        self.assertEqual((self.record, self.api, self.worker()), ([], [], None))


class Loader(unittest.TestCase):
    setUp, environment = Script.setUp, Script.environment

    TOKEN = {"FAMILY_DIRECTORY_ACCESS_ID": "example.access", "FAMILY_DIRECTORY_ACCESS_SECRET": "example-half"}

    def load(self, held, **more):
        f = self.here / "workers-stage_family"
        f.unlink(missing_ok=True)
        if held is not None:
            f.write_text(json.dumps([json.dumps(held)]))
        (self.here / "worker").unlink(missing_ok=True)
        r = subprocess.run(["bash", str(ROOT / "scripts/workers-stage-secrets.sh"), "family"], capture_output=True, text=True, env=self.environment(ALONE="1", **more), timeout=60)
        given = json.loads((self.here / "worker").read_text()) if (self.here / "worker").exists() else None
        self.assertEqual(r.returncode == 0, given is not None, r.stderr)
        for secret in ("example-half", "ab" * 32):
            self.assertNotIn(secret, r.stdout + r.stderr)
        return given

    def test_the_script_s_call_gives_the_token_and_the_one_key_and_nothing_else(self):
        key, too = "ab" * 32, {"FAMILY_VISITOR_KEY_TOO": "1"}
        self.assertEqual(self.load({"FAMILY_VISITOR_KEY": key}, **too), {**self.TOKEN, "FAMILY_VISITOR_KEY": key})
        for held in (None, {"FAMILY_VISITOR_KEY": f"{key},{key}"}, {"FAMILY_VISITOR_KEYS": key}, {"FAMILY_VISITOR_KEY": key, "FAMILY_API_ORIGIN": "x"},
                     {"FAMILY_DIRECTORY_ACCESS_ID": "x", "FAMILY_VISITOR_KEY": key}):
            self.assertIsNone(self.load(held, **too), held)

    def test_called_by_itself_it_gives_the_token_alone_whatever_key_is_recorded(self):
        # a key that is recorded may be one that the API doesn't know yet: a change may have stopped there
        for held in (None, {"FAMILY_VISITOR_KEY": "ab" * 32}):
            self.assertEqual(self.load(held), self.TOKEN)
        self.assertNotIn("--secret-id workers-stage/family ", (self.here / "log").read_text() + " ")
        for token in ({"FAMILY_DIRECTORY_ACCESS_ID": "example.access"}, {**self.TOKEN, "OTHER": "x"}, {**self.TOKEN, "FAMILY_DIRECTORY_ACCESS_SECRET": ""}):
            self.assertIsNone(self.load(None, SITE_TOKEN=json.dumps(token)))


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
