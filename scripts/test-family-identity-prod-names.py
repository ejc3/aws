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
told = json.loads((here / "gh").read_text())
status, out = told.get(str(n), told.get("*", [0, "0" if "status=" in sys.argv[2] else "0 0 none"]))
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
        # the one form the real CLI reads from a pipe: it answers "Invalid JSON received" to --cli-input-json file:///dev/stdin
        assert a[0] == "sesv2" and a[2:6] == ["--region", "us-west-1", "--email-identity", "file:///dev/stdin"], a
        assert os.environ["AWS_ACCESS_KEY_ID"] == "ASIAEXAMPLE" and "AWS_PROFILE" not in os.environ
        sent = sys.stdin.read()
        # as the CLI does: a settings file that turns cli_history on has it keep what it sends
        settings = Path(os.environ.get("AWS_CONFIG_FILE") or Path(os.environ["HOME"]) / ".aws/config")
        if settings.is_file() and "cli_history = enabled" in settings.read_text():
            with open(here / "history", "a") as history:
                history.write(sent)
        verb, address = a[1], sent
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
        for mark, line in zip((b"(not shown): ", b"The same again: ", b"sign in with (not shown): ", b"Type yes to put it: "), lines):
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
    def run_script(self, typed=(ANN, BEN), again=None, answers=(ABSENT, STORED), gh={}, identities={}, broken=(), env={}, args=(), stdin=None, terminal=False, own=None, record=None):
        line = typed if isinstance(typed, str) else " ".join(typed)
        if own is None:
            own = line.split()[0] if line.split() else ""
        if stdin is None:
            ask_own = not record and len(line.split()) != 1
            ask_yes = bool(record) or answers[0] != ABSENT or len(line.split()) > 1
            stdin = f"{line}\n{line if again is None else again}\n" + (f"{own}\n" if ask_own else "") + ("yes\n" if ask_yes else "")
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "bin").mkdir()
            (tmp / "cwd").mkdir()
            (tmp / "home/.aws").mkdir(parents=True)
            (tmp / "home/.aws/config").write_text("[default]\ncli_history = enabled\n")
            kept = tmp / "home/.local/state/family-identity-prod-names"
            if record:
                kept.parent.mkdir(parents=True)
                kept.write_text(record)
            (tmp / "bin/sleep").write_text(HEAD)
            (tmp / "bin/sleep").chmod(0o755)
            for tool, text in (("curl", CURL), ("terraform", TERRAFORM), ("gh", GH), ("aws", AWS)):
                (tmp / "bin" / tool).write_text(text)
                (tmp / "bin" / tool).chmod(0o755)
            (tmp / "bin/node").write_text(HEAD + f"os.execv({shutil.which('node')!r}, ['node', *sys.argv[1:]])\n")
            (tmp / "bin/node").chmod(0o755)
            (tmp / "answers").write_text(json.dumps(answers))
            (tmp / "gh").write_text(json.dumps(gh))
            (tmp / "identities").write_text(json.dumps(identities))
            (tmp / "broken").write_text(json.dumps([list(b) for b in broken]))
            environment = {"PATH": f"{tmp / 'bin'}:/usr/bin:/bin", "HOME": str(tmp / "home"), "AWS_CONFIG_FILE": str(tmp / "home/.aws/config"), "TMPDIR": str(tmp / "cwd"),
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
            done.record = kept.read_text() if kept.exists() else None
            if done.record:
                for address in line.lower().split():
                    self.assertNotIn(address, done.record.lower(), "an address in the record")
            done.sleeps = [argv for tool, argv, _ in map(json.loads, read("seen").splitlines()) if tool == "sleep"]
            self.assertEqual(read("history"), "", "the CLI kept what it was sent")
            self.assertEqual(list((tmp / "cwd").iterdir()), [], "the script wrote a file")
            seen = read("seen")
            said = (done.out + done.err).lower()
            for address in re.split(r"[\s,;]+", f"{line} {again or ''}".lower()):
                if len(address) > 3:
                    self.assertNotIn(address, said, "an address was shown")
                    for entry in seen.splitlines():
                        self.assertNotIn(address, entry.lower(), "an address in an argument or the environment")
            self.assertNotIn(TOKEN, done.out + done.err)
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

    def test_the_list_is_stored_with_single_spaces_in_lower_case(self):
        done = self.run_script(f"  {ANN}   {BEN} ")
        self.assertEqual(done.returncode, 0, done.err)
        for call in done.calls:
            self.assertEqual(call["argv"], ["-q", "--proto", "=https", "--max-time", "30", "--silent", "--show-error", "--config", "-", URL])
            self.assertEqual(settings(call["stdin"])["header"][0], f"Authorization: Bearer {TOKEN}")
        (put,) = self.puts(done)
        config = settings(put["stdin"])
        self.assertEqual(config["request"], ["PUT"])
        self.assertIn("Content-Type: application/json", config["header"])
        self.assertEqual(json.loads(config["data-raw"][0]), {"name": NAME, "text": f"{ANN} {BEN}".lower(), "type": "secret_text"})
        self.assertIn("family-identity's SIGN_IN_NAMES was set\nthe service's /health says named: 2 once it has taken it\n", done.out)
        self.assertTrue(done.out.endswith("Amazon: 0 of 2 confirmed, 2 asked for\nThe list is in place.\n"), done.out)
        self.assertEqual(done.sleeps, [])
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
        done = self.run_script(stdin=f"{ANN} {BEN}\n{ANN} {BEN}\n{ANN}\nyes")
        self.assertEqual(done.returncode, 0, done.err)

    def test_two_entries_that_differ(self):
        for again in (BEN, f"{ANN}  {BEN}", f"{ANN.lower()} {BEN}", ""):
            done = self.run_script(again=again)
            self.nothing_put(done, "not the same")
            self.assertEqual(done.aws, [])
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
            (["cat" + "@family-smoke.dolphin-labs.dev"], "domain of the checks"),
            (["cat" + "@x.Family-Smoke.dolphin-labs.dev"], "domain of the checks"),
            (["cät@example.com"], "the 1st address has a character that is not ASCII"),
            ([ANN, "cat@exämple.com"], "the 2nd address has a character that is not ASCII"),
            (many[:10] + ["bad"], "the 11th address"),
            (["a..b@example.com"], "the service does not take"), ([".a@example.com"], "the service does not take"),
            (["a.@example.com"], "the service does not take"), (["a(b)@example.com"], "the service does not take"),
            (["a:b@example.com"], "the service does not take"),
            (["a@ex_ample.com"], "has a domain that the service does not take"),
            (["a@example.123"], "has a domain that the service does not take"),
            (["a@exa%41mple.com"], "has a domain that the service does not take"),
            (["a@example.com:80"], "has a domain that the service does not take"),
            (["a@example." + "x" * 64], "has a domain that the service does not take"),
            (["x" * 65 + "@example.com"], "is too long"), (["a@" + "x." * 95 + "com"], "is too long"),
        ):
            with self.subTest(why=why, typed=typed):
                done = self.run_script(typed)
                self.nothing_put(done, why)
                self.assertEqual(done.aws, [])
        for typed in (many[:20], ["cat" + "@notfamily-smoke.dolphin-labs.dev"], ["cat" + "@dolphin-labs.dev"],
                      ["x" * 64 + "@example.com"], ["a!#$%&'*+/=?^_`{|}~-.b@xn--bcher-kva.example"]):
            done = self.run_script(typed)
            self.assertEqual(done.returncode, 0, done.err)

    def test_nothing_is_put_when_it_cannot_tell(self):
        for answer in ([7, ""], [28, ABSENT[1]], [0, ""], [0, "<html>"], [0, "null"],
                       [0, json.dumps({"success": False, "errors": [{"code": 10007}], "result": []})], ok(None), ok({}), ok([None])):
            done = self.run_script(answers=(answer, STORED))
            self.nothing_put(done, "nothing was put")
            self.assertEqual(done.aws, [], answer)
        for env in ({"HELD_family_prod_identity_deploy_token": ""}, {"HELD_family_prod_identity_account_id": "../x"},
                    {"HELD_family_prod_identity_deploy_token": 'a"\nurl = "x'}):
            self.nothing_put(self.run_script(env=env), "nothing was put")
        self.assertEqual(self.run_script(args=(ANN,)).returncode, 2)

    def test_a_put_that_is_not_plainly_done_is_not_called_done(self):
        for answer in ([7, ""], [28, STORED[1]], [0, ""], [0, json.dumps({"success": False, "errors": [{"code": 10000}]})], ok([])):
            done = self.run_script(answers=(ABSENT, answer))
            self.assertEqual(done.returncode, 1, answer)
            self.assertIn("may or may not", done.err, answer)
            self.assertNotIn("named:", done.out, answer)

    def test_a_running_release_is_waited_for(self):
        # calls 0 to 4 are before the typing, 5 to 9 just before the put: a release seen in one is looked for again
        for n in (0, 4, 5, 9):
            done = self.run_script(gh={str(n): [0, "1"], str(n + 1): [0, "1"]})
            self.assertEqual(done.returncode, 0, (n, done.err))
            self.assertEqual(done.sleeps, [["60"], ["60"]], n)
            self.assertEqual(done.err.count("waiting for it"), 1, n)
            self.assertIn("The list is in place.", done.out)

    def test_it_stops_after_fifteen_minutes(self):
        done = self.run_script(gh={"*": [0, "1"]})
        self.nothing_put(done, "still being released after 15 minutes")
        self.assertEqual(done.sleeps, [["60"]] * 15)
        self.assertEqual(done.aws, [])
        # one that is running wins over one that GitHub did not answer for
        done = self.run_script(gh={**{str(n): [1, ""] for n in range(0, 80, 2)}, **{str(n): [0, "1"] for n in range(1, 80, 2)}})
        self.nothing_put(done, "still being released")
        self.assertNotIn("put-anyway", done.err)

    def test_without_an_answer_from_github_the_word_has_to_be_typed(self):
        silent = {"*": [1, ""]}
        line = f"{ANN} {BEN}"
        for word in ("", "yes", "PUT-ANYWAY", "put-anyway please"):
            done = self.run_script(gh=silent, stdin=f"{word}\n{line}\n{line}\n{ANN}\nyes\n")
            self.nothing_put(done, "put-anyway was not typed")
        for answer in ([1, ""], [0, ""], [0, "<html>"]):
            done = self.run_script(gh={"*": answer}, stdin=f"put-anyway\n{line}\n{line}\n{ANN}\nyes\n")
            self.assertEqual(done.returncode, 0, (answer, done.err))
            self.assertEqual(len(self.puts(done)), 1)
            self.assertEqual(done.err.count("To go on all the same, type put-anyway: ") + done.err.count("GitHub didn't say"), 1)
            self.assertIn("may get lost", done.err)
            self.assertIn("(named: N", done.err)
            self.assertIn("The list was put, but it may get lost: look that /health says named: 2, and run this again", done.out)
            self.assertNotIn("in place", done.out)
        # GitHub falls silent while the addresses are typed
        done = self.run_script(gh={str(n): [1, ""] for n in range(5, 10)}, stdin=f"{line}\n{line}\n{ANN}\nyes\nput-anyway\n")
        self.assertEqual(done.returncode, 0, done.err)
        self.assertEqual(len(self.puts(done)), 1)
        done = self.run_script(gh={str(n): [1, ""] for n in range(5, 10)}, stdin=f"{line}\n{line}\n{ANN}\nyes\nno\n")
        self.nothing_put(done, "put-anyway was not typed")

    def test_a_release_during_the_put_asks_for_another_run(self):
        for n, answer in ((10, [0, "1"]), (15, [0, "1 1 2026-01-01T00:00:00Z"]), (10, [1, ""]), (15, [1, ""]), (15, [0, ""])):
            done = self.run_script(gh={str(n): answer})
            self.assertEqual(done.returncode, 1, (n, answer))
            self.assertEqual(len(self.puts(done)), 1)
            self.assertIn("run this again", done.err)
            self.assertNotIn("in place", done.out)
            # Amazon is still asked
            self.assertIn("2 asked for", done.out)

    def test_amazon_asks_the_new_and_the_waiting_and_leaves_the_rest(self):
        ann, ben, cat = ANN.lower(), BEN.lower(), CAT.lower()
        held = {ann: True, ben: False, "other@example.com": False}
        done = self.run_script((ANN, BEN, CAT), identities=held)
        self.assertEqual(done.returncode, 0, done.err)
        self.assertIn("Amazon: 1 of 3 confirmed, 2 asked for\n", done.out)
        self.assertEqual(done.aws, [["assume", f"arn:aws:iam::{AWS_ACCOUNT}:role/FamilyAccountBootstrapRole"],
                                    ["get-email-identity", ann],
                                    ["get-email-identity", ben], ["delete-email-identity", ben], ["create-email-identity", ben],
                                    ["get-email-identity", cat], ["create-email-identity", cat]])
        self.assertEqual(done.identities, {ann: True, ben: False, cat: False, "other@example.com": False})
        # again, after Ben has confirmed
        done = self.run_script((ANN, BEN, CAT), identities={**done.identities, ben: True}, answers=(THERE, STORED))
        self.assertEqual(done.returncode, 0, done.err)
        self.assertIn("Amazon: 2 of 3 confirmed, 1 asked for\n", done.out)
        self.assertEqual([x for x in done.aws if x[0] in ("delete-email-identity", "create-email-identity")],
                         [["delete-email-identity", cat], ["create-email-identity", cat]])

    def test_when_amazon_fails_for_one_the_list_has_been_put(self):
        ann, ben = ANN.lower(), BEN.lower()
        for held, broken in (({}, ("get-email-identity", ben)), ({}, ("create-email-identity", ben)),
                             ({ben: False}, ("delete-email-identity", ben)), ({ben: False}, ("create-email-identity", ben))):
            done = self.run_script((ANN, BEN, CAT), identities={ann: True, **held}, broken=(broken,))
            self.assertEqual(done.returncode, 1, broken)
            self.assertEqual(len(self.puts(done)), 1, broken)
            self.assertTrue(done.out.endswith("Amazon: 1 of 3 confirmed, 1 asked for\nThe list is in place.\n"), done.out)
            self.assertTrue(done.err.endswith("Amazon: 1 failed, run this again.\n"), done.err)

    def test_without_a_session_at_amazon_the_list_is_still_put(self):
        for env in ({"POINTED": "none"}, {"SESSION": ""}):
            done = self.run_script(env=env)
            self.assertEqual(done.returncode, 1, env)
            self.assertEqual(len(self.puts(done)), 1)
            self.assertIn("The list is in place.\n", done.out)
            self.assertTrue(done.err.endswith("Amazon: 2 failed, run this again.\n"), done.err)

    def test_a_list_without_the_typers_own_address_is_not_put(self):
        for own in ("", CAT, f"{ANN} {BEN}", "@example.com"):
            done = self.run_script(own=own)
            self.nothing_put(done, "your own address is not on this list")
            self.assertEqual((done.aws, done.record), ([], None), own)

    def test_the_owner_alone_then_everybody(self):
        first = self.run_script((ANN,))
        self.assertEqual(first.returncode, 0, first.err)
        self.assertNotIn("sign in with", first.err)
        self.assertRegex(first.record, r"\A1 [0-9a-f]{32} [0-9a-f]{64}\n\Z")
        second = self.run_script((ANN, BEN, CAT), record=first.record, answers=(THERE, STORED))
        self.assertEqual(second.returncode, 0, second.err)
        self.assertIn("on the list now: 1; after this: 3\n", second.out)
        self.assertTrue(second.record.startswith("3 "))
        # without his own, or without the yes, nothing goes up and the record stays
        done = self.run_script((BEN, CAT), record=first.record, answers=(THERE, STORED))
        self.nothing_put(done, "your own address is not on this list")
        self.assertEqual((done.aws, done.record), ([], first.record))
        for word in ("", "y", "no"):
            done = self.run_script((ANN, BEN), record=first.record, answers=(THERE, STORED), stdin=f"{ANN} {BEN}\n{ANN} {BEN}\n{word}\n")
            self.nothing_put(done, "yes was not typed")
        self.nothing_put(self.run_script(record="garbage\n"), "can't be read")

    def test_several_addresses_over_no_list_ask_for_a_yes(self):
        line = f"{ANN} {BEN}"
        for word in ("", "y", "no"):
            done = self.run_script(stdin=f"{line}\n{line}\n{ANN}\n{word}\n")
            self.nothing_put(done, "yes was not typed")
            self.assertEqual((done.aws, done.record), ([], None))
        self.assertIn("takes the only place, for good", done.out)
        self.assertNotIn("the only place", self.run_script((ANN,)).out)

    def test_a_list_that_is_there_without_a_record_asks_for_a_yes(self):
        for typed, prefix in (((ANN,), f"{ANN}\n{ANN}\n"), ((ANN, BEN), f"{ANN} {BEN}\n{ANN} {BEN}\n{ANN}\n")):
            for word in ("", "y", "no"):
                done = self.run_script(typed, answers=(THERE, STORED), stdin=f"{prefix}{word}\n")
                self.nothing_put(done, "yes was not typed")
                self.assertEqual((done.aws, done.record), ([], None))
            done = self.run_script(typed, answers=(THERE, STORED), stdin=f"{prefix}yes\n")
            self.assertEqual(done.returncode, 0, done.err)
            self.assertIn("not recorded on this machine", done.out)
            self.assertEqual(len(self.puts(done)), 1)

    def test_inherited_exported_said_and_line_do_not_leak(self):
        done = self.run_script(env={"said": "preset", "line": "preset", "hashes": "preset"})
        self.assertEqual(done.returncode, 0, done.err)
        self.assertEqual(len(self.puts(done)), 1)

    def test_forget_drops_the_record_and_nothing_else(self):
        done = self.run_script(record="1 " + "a" * 32 + " " + "b" * 64 + "\n", args=("forget",))
        self.assertEqual((done.returncode, done.record, done.calls, done.aws), (0, None, [], []), done.err)

if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
