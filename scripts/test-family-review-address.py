#!/usr/bin/env python3
"""scripts/family-review-address.sh: the review account's address goes from the keyboard into people/addresses and into the service, nobody sees it on the way,
everything else there stays, and whatever is wrong changes nothing."""
import json
import os
import pty
import select
import shutil
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts/family-review-address.sh"
README = (ROOT / "README.md").read_text()
ADDRESS = "typed.by-somebody@mail.example"
OTHERS = {"owner": "owner@example.com", "family": ["a@example.com", "b@example.com"], "claude_master_dashboard": [], "ünicode": "x"}

# Stand-ins for aws and node. Each notes how it was called and with which environment. Node itself runs what the script has in it, and
# the key script (its own tests: test-family-identity-stage-key.mjs) is only noted.
STUB = r"""#!%(python)s
import json, os, sys
from pathlib import Path
here, name, args = Path(%(here)r), Path(sys.argv[0]).name, sys.argv[1:]
with open(here / "calls", "a") as f:
    f.write(json.dumps([name, args]) + "\n")
with open(here / "environments", "a") as f:
    f.write(json.dumps(dict(os.environ)) + "\n")
fails = (here / "fails").read_text().split()
if name == "node":
    if args[0] == "--input-type=module": os.execv(%(node)r, [%(node)r, *args])
    if args[1] in fails: sys.exit("why it failed")
    print(f"did {args[1]}")
elif args[1] == "get-secret-value":
    if "get" in fails: sys.exit("AccessDenied")
    print(json.dumps(["version-1", (here / "secret").read_text()]))
elif args[1] == "put-secret-value":
    value = sys.stdin.read()
    if "put" in fails: sys.exit("AccessDenied")
    assert args[args.index("--version-stages") + 1] == "FAMILY_REVIEW_ADDRESS_NEXT", "it would be in use at once"
    (here / "next").write_text(value)
    print("version-2")
elif args[1] == "update-secret-version-stage":
    if "move" in fails: sys.exit("InvalidRequestException: it is not the current version any more")
    given = {k: args[args.index(k) + 1] for k in ("--version-stage", "--move-to-version-id", "--remove-from-version-id")}
    assert given == {"--version-stage": "AWSCURRENT", "--move-to-version-id": "version-2", "--remove-from-version-id": "version-1"}, given
    (here / "next").rename(here / "secret")
    print("{}")
else:
    sys.exit("not expected")
"""


class Address(unittest.TestCase):
    def setUp(self):
        self.here = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.here)
        (self.here / "bin").mkdir()
        node = shutil.which("node")
        for name in ("aws", "node"):
            stub = self.here / "bin" / name
            stub.write_text(STUB % {"python": shutil.which("python3"), "here": str(self.here), "node": node})
            stub.chmod(0o755)
        self.env = {**os.environ, "PATH": f"{self.here}/bin:{os.environ['PATH']}"}

    def run_it(self, secret, typed=ADDRESS, again=None, args=(), fails="", env=None):
        """What it said, how it ended, and what the secret holds afterwards."""
        for name, text in (("secret", secret if isinstance(secret, str) else json.dumps(secret)), ("fails", fails), ("calls", ""), ("environments", "")):
            (self.here / name).write_text(text)
        self.before = (self.here / "secret").read_text()
        ran = subprocess.run([SCRIPT, *args], input=f"{typed}\n{typed if again is None else again}\n", capture_output=True, text=True, env={**self.env, **(env or {})}, cwd="/", timeout=60)
        self.said = ran.stdout + ran.stderr
        self.after = (self.here / "secret").read_text()
        self.calls = [json.loads(line) for line in (self.here / "calls").read_text().splitlines()]
        for value in {typed, again} - {None, ""}:
            self.assertNotIn(value, self.said)
            self.assertNotIn(value, (self.here / "calls").read_text())
            self.assertNotIn(value, (self.here / "environments").read_text())
        return ran.returncode

    def did(self):
        return [args[1:] for name, args in self.calls if name == "node" and args[0] == "scripts/family-identity-stage-key.mjs"]

    def refused(self, why, *args, **kwargs):
        self.assertNotEqual(self.run_it(*args, **kwargs), 0, why)
        self.assertIn(why, self.said)
        self.assertIn("nothing was changed", self.said)
        self.assertEqual(self.after, self.before, why)
        self.assertEqual(self.did(), [], why)
        self.assertNotIn("put-secret-value", (self.here / "calls").read_text())

    def test_the_address_is_stored_beside_what_is_there_and_then_made_and_loaded(self):
        for smoke in (None, {}, {"other": {"kept": 1}, "household_id": "example-home", "review_email": "not one"}):
            self.assertEqual(self.run_it(OTHERS if smoke is None else {**OTHERS, "family_stage_smoke": smoke}), 0, self.said)
            self.assertEqual(json.loads(self.after), {**OTHERS, "family_stage_smoke": {**(smoke or {}), "review_email": ADDRESS}})
            self.assertEqual(self.did(), [["review", "anew"], ["load"]])
            self.assertIn("did load", self.said)

    def test_what_is_typed_wrong_changes_nothing(self):
        for typed in ("no-address", "a@b", "two@example.com three@example.com", 'quote"d@example.com', "x@family-smoke.invalid", "a@example.com,", "$(id)@example.com x"):
            self.refused("that is no address", OTHERS, typed=typed)
        self.refused("too long", OTHERS, typed=f"{'a' * 60}@example.com")
        self.refused("not the same address twice", OTHERS, typed="")
        self.refused("not the same address twice", OTHERS, again="typed.by-sombody@mail.example")
        self.assertNotIn("get-secret-value", (self.here / "calls").read_text())

    def test_what_is_there_and_not_as_it_should_be_is_left_alone(self):
        for smoke in (None, [], "x"):
            self.refused("is no object", {**OTHERS, "family_stage_smoke": smoke})
        self.refused("holds no JSON", "private-example")
        self.assertNotIn("private-example", self.said)
        for secret in ("null", "[]", "{}", {"owner": "owner@example.com"}):
            self.refused("does not hold what it should", secret)

    def test_another_address_is_replaced_only_when_asked_to(self):
        there = {**OTHERS, "family_stage_smoke": {"review_email": "before@example.com", "other": 1}}
        self.refused("another usable address", there)
        self.assertNotIn("before@example.com", self.said)
        self.assertEqual(self.run_it(there, args=["anew"]), 0, self.said)
        self.assertEqual(json.loads(self.after), {**there, "family_stage_smoke": {**there["family_stage_smoke"], "review_email": ADDRESS}})
        self.assertEqual(self.did(), [["review", "anew"], ["load"]])

    def test_run_again_it_goes_on_where_it_stopped(self):
        self.assertNotEqual(self.run_it(OTHERS, fails="review"), 0)
        self.assertIn("the service doesn't have it yet", self.said)
        self.assertEqual(self.did(), [["review", "anew"]])
        # also with nothing said after its name: an older address that the service's container still has is replaced all the same
        self.assertNotEqual(self.run_it(self.after, fails="load"), 0)
        self.assertNotIn("put-secret-value", (self.here / "calls").read_text())
        self.assertEqual(self.run_it(self.after), 0, self.said)
        self.assertIn("already", self.said)
        self.assertEqual(self.after, self.before)
        self.assertEqual(self.did(), [["review", "anew"], ["load"]])

    def test_without_an_answer_from_aws_nothing_is_made(self):
        self.refused("could not read people/addresses", OTHERS, fails="get")
        self.assertNotEqual(self.run_it(OTHERS, fails="put"), 0)
        self.assertIn("could not store the address; nothing was changed", self.said)
        self.assertEqual((self.after, self.did()), (self.before, []))

    def test_whoever_changes_another_address_meanwhile_loses_nothing(self):
        self.assertNotEqual(self.run_it(OTHERS, fails="move"), 0)
        self.assertIn("somebody else changed people/addresses meanwhile", self.said)
        self.assertEqual((self.after, self.did()), (self.before, []))

    def test_the_callers_shell_makes_no_difference(self):
        # an exported SHELLOPTS turns these on in every bash below: each name set would be exported, and each line shown
        for options in ("allexport", "xtrace", "allexport:xtrace"):
            self.assertEqual(self.run_it(OTHERS, env={"SHELLOPTS": options, "ADDRESS": "x", "NEW": "x"}), 0, self.said)

    def test_other_words_are_refused_before_anything_is_asked(self):
        for args in (["again"], ["anew", "x"], [""]):
            self.assertEqual(self.run_it(OTHERS, args=args), 2)
            self.assertEqual(self.calls, [])

    def test_a_terminal_does_not_show_what_is_typed(self):
        for name, text in (("secret", json.dumps(OTHERS)), ("fails", ""), ("calls", ""), ("environments", "")):
            (self.here / name).write_text(text)
        pid, screen = pty.fork()
        if pid == 0:
            os.execve(SCRIPT, [str(SCRIPT)], self.env)
        shown, prompts = b"", [b"(not shown): ", b"Once more: "]
        while True:
            if not select.select([screen], [], [], 60)[0]:  # a guard against a hang, and no guess at how long it takes
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                self.fail(f"it said nothing for a minute, after {shown!r}")
            try:
                part = os.read(screen, 4096)
            except OSError:  # its end, on Linux
                break
            if not part:
                break
            shown += part
            if prompts and prompts[0] in shown:
                prompts.pop(0)
                os.write(screen, f"{ADDRESS}\n".encode())
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 0, shown)
        self.assertEqual(prompts, [])
        self.assertNotIn(ADDRESS.encode(), shown)
        self.assertEqual(json.loads((self.here / "secret").read_text())["family_stage_smoke"]["review_email"], ADDRESS)

    def test_the_readme_names_it_and_ci_runs_this(self):
        self.assertIn("scripts/family-review-address.sh", README)
        self.assertIn("scripts/test-family-review-address.py", (ROOT / ".github/workflows/lambda-tests.yml").read_text())


if __name__ == "__main__":
    unittest.main(buffer=True)
