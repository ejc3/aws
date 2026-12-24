#!/usr/bin/env python3
"""scripts/dolphin-labs-main-bypass.py against a `gh` that keeps one ruleset. Offline."""
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "dolphin-labs-main-bypass.py"
QUEUE = {"actor_id": 5944557, "actor_type": "Integration", "bypass_mode": "pull_request"}
CHECKS = ["dolphin / unit", "review decision", "head review", "preflight / checks"]
RULESET = {
    "id": 7,
    "name": "main-pr-required",
    "target": "branch",
    "enforcement": "active",
    "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
    "rules": [
        {"type": "deletion"},
        {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": c} for c in CHECKS]}},
    ],
    "updated_at": "2026-12-21T05:25:04Z",
    "bypass_actors": [QUEUE],
}
GH = f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
here = Path(os.environ["FAKE"])
live = json.loads((here / "live.json").read_text())
args = sys.argv[1:]
assert args.pop(0) == "api", args
if args[0] == "-X":
    assert args == ["-X", "PUT", "repos/dolphin-labs-hq/dolphin-labs/rulesets/7", "--input", "-"], args
    sent = json.load(sys.stdin)
    (here / "sent.json").write_text(json.dumps(sent))
    live.update(sent, **json.loads(os.environ.get("TWIST", "{{}}")))
    (here / "live.json").write_text(json.dumps(live))
    print(json.dumps(live))
elif args[0].endswith("/rulesets"):
    print(json.dumps([{{"id": 28, "name": "merge-queue-batches"}}, {{"id": 7, "name": live["name"]}}]))
else:
    assert args == ["repos/dolphin-labs-hq/dolphin-labs/rulesets/7"], args
    print(json.dumps(live))
"""


class Bypass(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.here = Path(folder.name)
        (self.here / "gh").write_text(GH)
        (self.here / "gh").chmod(0o755)
        self.ruleset = copy.deepcopy(RULESET)

    def run_it(self, *args, **env):
        (self.here / "live.json").write_text(json.dumps(self.ruleset))
        env = {**os.environ, "PATH": f"{self.here}:{os.environ['PATH']}", "FAKE": str(self.here), **env}
        return subprocess.run([sys.executable, "-B", str(SCRIPT), *args], env=env, text=True, capture_output=True)

    def sent(self):
        path = self.here / "sent.json"
        return json.loads(path.read_text()) if path.exists() else None

    def refused(self, done, why):
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn(why, done.stderr)

    def test_without_apply_it_says_what_would_change_and_writes_nothing(self):
        done = self.run_it("off")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("5944557", done.stdout)
        self.assertIn("nothing written", done.stdout)
        self.assertIsNone(self.sent())

    def test_off_empties_the_list_and_leaves_every_rule_as_it_is_live(self):
        # A rule changed since anybody saved a copy.
        self.ruleset["rules"].append({"type": "required_linear_history"})
        done = self.run_it("off", "--apply")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.sent()["bypass_actors"], [])
        self.assertEqual(self.sent()["rules"], self.ruleset["rules"])
        self.assertNotIn("updated_at", self.sent())

    def test_on_puts_back_the_queues_app_alone_for_merging_pull_requests_only(self):
        self.ruleset["bypass_actors"] = []
        done = self.run_it("on", "--apply")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.sent()["bypass_actors"], [QUEUE])
        self.assertEqual(self.sent()["rules"], self.ruleset["rules"])

    def test_a_second_time_changes_nothing(self):
        self.ruleset["bypass_actors"] = []
        self.assertIn("nothing to do", self.run_it("off", "--apply").stdout)
        self.assertIsNone(self.sent())

    def test_another_actor_there_is_not_dropped(self):
        self.ruleset["bypass_actors"].append({"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"})
        self.refused(self.run_it("off", "--apply"), "does not know")
        self.assertIsNone(self.sent())

    def test_an_account_that_may_not_see_the_list_is_told_so(self):
        del self.ruleset["bypass_actors"]
        self.refused(self.run_it("off", "--apply"), "does not administer")

    def test_a_ruleset_that_would_hold_the_queue_to_nothing_is_refused(self):
        for change, why in (
            (lambda r: r.update(enforcement="disabled"), "not active"),
            (lambda r: r["rules"][1]["parameters"]["required_status_checks"].pop(0), "dolphin / unit"),
            (lambda r: r.update(name="renamed"), "found 0"),
        ):
            self.ruleset = copy.deepcopy(RULESET)
            change(self.ruleset)
            self.refused(self.run_it("off", "--apply"), why)
            self.assertIsNone(self.sent())

    def test_what_github_kept_differently_is_said(self):
        self.refused(self.run_it("off", "--apply", TWIST='{"rules": []}'), "something else in: rules")


if __name__ == "__main__":
    unittest.main(buffer=True)
