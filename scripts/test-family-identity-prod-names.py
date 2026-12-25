#!/usr/bin/env python3
"""scripts/family-identity-prod-names.sh, run for real against stand-ins for curl, terraform, gh and aws: the typed addresses go
into the Worker's secret and to nowhere else that can be read. Offline; it needs node and jq.
Run: python3 -S -B scripts/test-family-identity-prod-names.py"""

import json
import os
from pathlib import Path
import pty
import re
import shutil
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/family-identity-prod-names.sh"
ACCOUNT, TOKEN, AWS_ACCOUNT = "a" * 32, "example-api-token", "111111111111"
NAME = "SIGN_IN_NAMES"
URL = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}/workers/scripts/family-identity/secrets"
ANN, BEN, CAT = "Ann.O'Hara@Example.com", "ben+home@example.org", "cat@mail.example.net"
RUNS = "repos/dolphin-labs-hq/dolphin-labs/actions/workflows/deploy-family-identity-prod.yml/runs"

# Each stand-in adds its arguments and environment to `seen`, where the test searches for what must not be there.
HEAD = f"""#!{sys.executable} -S
import json, os, sys
from pathlib import Path
here = Path(os.environ["STAND_IN"])
tool = Path(sys.argv[0]).name
with open(here / "seen", "a") as seen:
    seen.write(json.dumps([tool, sys.argv[1:], dict(os.environ)]) + "\\n")
"""
CURL = HEAD + """
n = len(list(here.glob("call-*")))
(here / f"call-{n}").write_text(json.dumps({"argv": sys.argv[1:], "stdin": sys.stdin.read()}))
status, body = json.loads((here / "answers").read_text())[n]
sys.stdout.write(body)
sys.exit(status)
"""
TERRAFORM = HEAD + """
assert sys.argv[1:3] == ["output", "-raw"]
value = os.environ.get("HELD_" + sys.argv[3])
if value is None:
    sys.exit(1)
sys.stdout.write(value)
"""
GH = HEAD + """
assert sys.argv[1] == "api" and sys.argv[3] == "--jq"
n = len(list(here.glob("gh-*")))
(here / f"gh-{n}").write_text(sys.argv[2])
status, out = json.loads((here / "gh").read_text()).get(str(n), [0, "0" if "status=" in sys.argv[2] else "0 0 none"])
print(out)
sys.exit(status)
"""
AWS = HEAD + """
a = sys.argv[1:]
with open(here / "aws-log", "a") as log:
    if a[:2] == ["ssm", "get-parameter"]:
        assert "/infra/family-prod" in a
        print(json.dumps({"account_id": os.environ.get("POINTED", "111111111111")}))
    elif a[:2] == ["sts", "assume-role"]:
        log.write(json.dumps(["assume", a[a.index("--role-arn") + 1]]) + "\\n")
        print(os.environ.get("SESSION", "ASIAEXAMPLE\\tfake-secret\\tfake-session"))
    else:
        assert a[0] == "sesv2" and a[2:6] == ["--region", "us-west-1", "--cli-input-json", "file:///dev/stdin"], a
        assert os.environ["AWS_ACCESS_KEY_ID"] == "ASIAEXAMPLE" and "AWS_PROFILE" not in os.environ
        verb, address = a[1], json.load(sys.stdin)["EmailIdentity"]
        log.write(json.dumps([verb, address]) + "\\n")
        state = json.loads((here / "identities").read_text())
        if [verb, address] in json.loads((here / "broken").read_text()):
            sys.exit(f"An error occurred (AccessDeniedException) about {address}")
        if verb == "create-email-identity":
            assert address not in state
            state[address] = False
        elif address not in state:
            print(f"An error occurred (NotFoundException) when calling: Email identity {address} does not exist.", file=sys.stderr)
            sys.exit(254)
        elif verb == "delete-email-identity":
            del state[address]
        else:
            print("True" if state[address] else "False")
        (here / "identities").write_text(json.dumps(state))
"""


def ok(result):
    return [0, json.dumps({"success": True, "errors": [], "result": result})]


ABSENT = ok([{"name": "OTHER", "type": "secret_text"}])
THERE = ok([{"name": NAME, "type": "secret_text"}])
STORED = ok({"name": NAME, "type": "secret_text"})


def settings(stdin):
    """curl's config as the script writes it: `name = "value"` lines."""
    found = {}
    for line in stdin.splitlines():
        name, value = re.fullmatch(r'([\w-]+) = "((?:[^"\\]|\\.)*)"', line).groups()
        found.setdefault(name, []).append(re.sub(r"\\(.)", r"\1", value))
    return found


def at_a_terminal(command, lines, **how):
    """Types each line at a real terminal, once the script has asked for it and the terminal has stopped echoing. What the
    terminal showed comes back as the output."""
    master, slave = pty.openpty()
    shown = bytearray()
    process = subprocess.Popen(command, stdin=slave, stdout=slave, stderr=slave, start_new_session=True, **how)
    hung = threading.Timer(120, process.kill)
    hung.start()

    def read_to(mark):
        while mark is None or mark not in shown:
            try:
                part = os.read(master, 4096)
            except OSError:
                return
            shown.extend(part)

    try:
        for mark, line in zip((b"(not shown): ", b"The same again: "), lines):
            read_to(mark)
            end = time.monotonic() + 30
            while termios.tcgetattr(slave)[3] & termios.ECHO:
                if time.monotonic() > end:
                    process.kill()
                    raise AssertionError("the terminal kept echoing while an address was asked for")
                time.sleep(0.01)
            os.write(master, line.encode() + b"\n")
        os.close(slave)
        slave = None
        read_to(None)
        process.wait()
    finally:
        hung.cancel()
        process.kill()
        process.wait()
        os.close(master)
        if slave is not None:
            os.close(slave)
    return subprocess.CompletedProcess(command, process.returncode, bytes(shown), b"")


class Names(unittest.TestCase):
    def run_script(self, typed=(ANN, BEN), again=None, answers=(ABSENT, STORED), gh={}, identities={}, broken=(), env={}, args=(), stdin=None, terminal=False):
        line = typed if isinstance(typed, str) else " ".join(typed)
        if stdin is None:
            stdin = f"{line}\n{line if again is None else again}\n"
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "bin").mkdir()
            (tmp / "cwd").mkdir()
            for tool, text in (("curl", CURL), ("terraform", TERRAFORM), ("gh", GH), ("aws", AWS)):
                (tmp / "bin" / tool).write_text(text)
                (tmp / "bin" / tool).chmod(0o755)
            (tmp / "bin/node").write_text(HEAD + f"os.execv({shutil.which('node')!r}, ['node', *sys.argv[1:]])\n")
            (tmp / "bin/node").chmod(0o755)
            (tmp / "answers").write_text(json.dumps(answers))
            (tmp / "gh").write_text(json.dumps(gh))
            (tmp / "identities").write_text(json.dumps(identities))
            (tmp / "broken").write_text(json.dumps([list(b) for b in broken]))
            environment = {"PATH": f"{tmp / 'bin'}:/usr/bin:/bin", "HOME": str(tmp / "cwd"), "TMPDIR": str(tmp / "cwd"),
                           "STAND_IN": str(tmp), "AWS_PROFILE": "example-profile",
                           "HELD_family_prod_identity_deploy_token": TOKEN, "HELD_family_prod_identity_account_id": ACCOUNT, **env}
            # traced and exporting everything, as a careless caller might run it
            command = ["bash", "-a", "-x", str(SCRIPT), *args]
            if terminal:
                done = at_a_terminal(command, stdin.splitlines(), cwd=tmp / "cwd", env=environment)
            else:
                done = subprocess.run(command, input=stdin.encode(), cwd=tmp / "cwd", env=environment, capture_output=True, timeout=120)
            read = lambda name: (tmp / name).read_text() if (tmp / name).exists() else ""
            done.out, done.err = done.stdout.decode(), done.stderr.decode()
            done.calls = [json.loads(read(f"call-{n}")) for n in range(len(list(tmp.glob("call-*"))))]
            done.gh = [read(f"gh-{n}") for n in range(len(list(tmp.glob("gh-*"))))]
            done.aws = [json.loads(x) for x in read("aws-log").splitlines()]
            done.identities = json.loads(read("identities"))
            self.assertEqual(list((tmp / "cwd").iterdir()), [], "the script wrote a file")
            seen = read("seen")
            said = done.out + done.err
            for address in re.split(r"[\s,;]+", f"{line} {again or ''}"):
                if len(address) > 3:
                    self.assertNotIn(address, said, "an address was shown")
                    for entry in seen.splitlines():
                        self.assertNotIn(address, entry, "an address in an argument or the environment")
            self.assertNotIn(TOKEN, said)
            for entry in map(json.loads, seen.splitlines()):
                tool, argv, environ = entry
                self.assertNotIn(TOKEN, json.dumps(argv))
                # node builds curl's config, and alone is handed the token; terraform's stand-in holds it for the test
                if tool != "node":
                    self.assertNotIn(TOKEN, json.dumps({k: v for k, v in environ.items() if not k.startswith("HELD_")}), tool)
            return done

    def puts(self, done):
        return [c for c in done.calls if "request" in settings(c["stdin"])]

    def nothing_put(self, done, why):
        self.assertEqual(done.returncode, 1, (done.out, done.err))
        self.assertIn(why, done.err)
        self.assertEqual(self.puts(done), [])

    def test_the_list_is_stored_with_single_spaces(self):
        done = self.run_script(f"  {ANN}   {BEN} ")
        self.assertEqual(done.returncode, 0, done.err)
        for call in done.calls:
            self.assertEqual(call["argv"], ["-q", "--proto", "=https", "--max-time", "30", "--silent", "--show-error", "--config", "-", URL])
            self.assertEqual(settings(call["stdin"])["header"][0], f"Authorization: Bearer {TOKEN}")
        (put,) = self.puts(done)
        config = settings(put["stdin"])
        self.assertEqual(config["request"], ["PUT"])
        self.assertIn("Content-Type: application/json", config["header"])
        self.assertEqual(json.loads(config["data-raw"][0]), {"name": NAME, "text": f"{ANN} {BEN}", "type": "secret_text"})
        self.assertIn("family-identity's SIGN_IN_NAMES was set\nthe service's /health says named: 2 once it has taken it\n", done.out)
        # five states before asking, five before the put, five and the ended runs after it
        self.assertEqual(len(done.gh), 16)
        self.assertTrue(all(url.startswith(RUNS + "?") for url in done.gh))

    def test_nothing_typed_shows_on_a_terminal(self):
        # run_script searches all that the terminal showed
        done = self.run_script(terminal=True)
        self.assertEqual(done.returncode, 0, done.out)
        self.assertIn("named: 2", done.out)

    def test_a_list_that_is_there_is_replaced(self):
        done = self.run_script(answers=(THERE, STORED))
        self.assertEqual(done.returncode, 0, done.err)
        self.assertEqual(len(self.puts(done)), 1)
        self.assertIn("SIGN_IN_NAMES was replaced\n", done.out)

    def test_the_last_line_needs_no_newline(self):
        done = self.run_script(stdin=f"{ANN} {BEN}\n{ANN} {BEN}")
        self.assertEqual(done.returncode, 0, done.err)

    def test_two_entries_that_differ(self):
        for again in (BEN, f"{ANN}  {BEN}", f"{ANN.lower()} {BEN}", ""):
            done = self.run_script(again=again)
            self.nothing_put(done, "not the same")
            self.assertEqual([x[0] for x in done.aws], ["assume"])
        self.nothing_put(self.run_script(stdin=""), "nothing could be read")
        self.nothing_put(self.run_script(stdin=f"{ANN}\n"), "nothing could be read")

    def test_each_rule(self):
        many = [f"person{n}@example.com" for n in range(21)]
        for typed, why in (
            ("", "no address was given"), ("    ", "no address was given"), (many, "more than 20"),
            ([ANN, "nobody.example.com"], "the 2nd address does not have exactly one @"),
            (["two@@example.com"], "the 1st address does not have exactly one @"),
            (["a@b@example.com"], "the 1st address does not have exactly one @"),
            (["@example.com"], "the 1st address does not have exactly one @"),
            ([ANN, BEN, "cat@localhost"], "the 3rd address has no dot in its domain"),
            (["cat@example."], "the 1st address has no dot"), (["cat@.com"], "the 1st address has no dot"),
            (f"{ANN}\t{BEN}", "the 1st address has whitespace or a control character"),
            ([ANN, "ben\x01x@example.com"], "the 2nd address has whitespace or a control character"),
            ([ANN + "\r"], "the 1st address has whitespace or a control character"),
            ([ANN + ",", BEN], "the 1st address has a comma"), (['"ben"@example.com'], "the 1st address has a comma"),
            (["<ben@example.com>"], "the 1st address has a comma"), (["b\\n@example.com"], "the 1st address has a comma"),
            ([ANN, ANN.lower()], "the 2nd address is there twice"), ([ANN.lower(), ANN], "the 2nd address is there twice"),
            (["cat@example.invalid"], "ending .invalid"), (["cat@Example.INVALID"], "ending .invalid"),
            (["cat@family-smoke.dolphin-labs.dev"], "domain of the checks"),
            (["cat@x.Family-Smoke.dolphin-labs.dev"], "domain of the checks"),
            (["cät@example.com"], "the 1st address has a character that is not ASCII"),
            ([ANN, "cat@exämple.com"], "the 2nd address has a character that is not ASCII"),
            (many[:10] + ["bad"], "the 11th address"),
        ):
            with self.subTest(why=why, typed=typed):
                done = self.run_script(typed)
                self.nothing_put(done, why)
                self.assertEqual([x[0] for x in done.aws], ["assume"])
        for typed in (many[:20], ["cat@notfamily-smoke.dolphin-labs.dev"], ["cat@dolphin-labs.dev"]):
            done = self.run_script(typed)
            self.assertEqual(done.returncode, 0, done.err)

    def test_nothing_is_put_when_it_cannot_tell(self):
        for answer in ([7, ""], [28, ABSENT[1]], [0, ""], [0, "<html>"], [0, "null"],
                       [0, json.dumps({"success": False, "errors": [{"code": 10007}], "result": []})], ok(None), ok({}), ok([None])):
            done = self.run_script(answers=(answer, STORED))
            self.nothing_put(done, "nothing was put")
            self.assertEqual(done.aws, [], answer)
        for env in ({"HELD_family_prod_identity_deploy_token": ""}, {"HELD_family_prod_identity_account_id": "../x"},
                    {"HELD_family_prod_identity_deploy_token": 'a"\nurl = "x'}, {"POINTED": "none"}, {"SESSION": ""}):
            self.nothing_put(self.run_script(env=env), "nothing was put")
        self.assertEqual(self.run_script(args=(ANN,)).returncode, 2)

    def test_a_put_that_is_not_plainly_done_is_not_called_done(self):
        for answer in ([7, ""], [28, STORED[1]], [0, ""], [0, json.dumps({"success": False, "errors": [{"code": 10000}]})], ok([])):
            done = self.run_script(answers=(ABSENT, answer))
            self.assertEqual(done.returncode, 1, answer)
            self.assertIn("may or may not", done.err, answer)
            self.assertNotIn("named:", done.out, answer)

    def test_a_release_that_runs_or_waits_refuses(self):
        # calls 0 to 4 are before the typing, 5 to 9 just before the put
        for n in (0, 1, 2, 3, 4, 5, 9):
            for answer in ([0, "1"], [1, ""], [0, ""]):
                done = self.run_script(gh={str(n): answer})
                self.nothing_put(done, "being released")
                self.assertEqual(done.aws == [], n < 5, n)

    def test_a_release_during_the_put_asks_for_another_run(self):
        for n, answer in ((10, [0, "1"]), (15, [0, "1 1 2026-01-01T00:00:00Z"]), (15, [1, ""]), (15, [0, ""])):
            done = self.run_script(gh={str(n): answer})
            self.assertEqual(done.returncode, 1, (n, answer))
            self.assertEqual(len(self.puts(done)), 1)
            self.assertIn("run this again", done.err)
            self.assertNotIn("named:", done.out)

    def test_amazon_asks_the_new_and_the_waiting_and_leaves_the_rest(self):
        held = {ANN: True, BEN: False, "other@example.com": False}
        done = self.run_script((ANN, BEN, CAT), identities=held)
        self.assertEqual(done.returncode, 0, done.err)
        self.assertIn("Amazon: 1 of 3 confirmed, 2 asked for\n", done.out)
        self.assertEqual(done.aws, [["assume", f"arn:aws:iam::{AWS_ACCOUNT}:role/FamilyAccountBootstrapRole"],
                                    ["get-email-identity", ANN],
                                    ["get-email-identity", BEN], ["delete-email-identity", BEN], ["create-email-identity", BEN],
                                    ["get-email-identity", CAT], ["create-email-identity", CAT]])
        self.assertEqual(done.identities, {ANN: True, BEN: False, CAT: False, "other@example.com": False})
        # again, after Ben has confirmed
        done = self.run_script((ANN, BEN, CAT), identities={**done.identities, BEN: True}, answers=(THERE, STORED))
        self.assertEqual(done.returncode, 0, done.err)
        self.assertIn("Amazon: 2 of 3 confirmed, 1 asked for\n", done.out)
        self.assertEqual([x for x in done.aws if x[0] in ("delete-email-identity", "create-email-identity")],
                         [["delete-email-identity", CAT], ["create-email-identity", CAT]])

    def test_an_amazon_failure_is_counted_and_nothing_is_put(self):
        for held, broken in (({}, ("get-email-identity", BEN)), ({}, ("create-email-identity", BEN)),
                             ({BEN: False}, ("delete-email-identity", BEN)), ({BEN: False}, ("create-email-identity", BEN))):
            done = self.run_script((ANN, BEN, CAT), identities={ANN: True, **held}, broken=(broken,))
            self.nothing_put(done, "Amazon did not do all of it")
            self.assertIn("Amazon: 1 of 3 confirmed, 1 asked for, 1 failed\n", done.out)


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
