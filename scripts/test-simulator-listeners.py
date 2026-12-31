#!/usr/bin/env python3
"""simulator-listeners.sh with a fake gh: each managed label (ios-simulator, ios-pool, ios-queue, ios-fast, ios-audio) on exactly the
runners its MANAGED entry names (#1364), and given only to a Mac that passed mac-ready.yml's check for it (#1468)."""

import re

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).with_name("simulator-listeners.sh")
FAKE = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
args = sys.argv[1:]
assert args[0] == "api"
CHECK = "repos/dolphin-labs-hq/dolphin-labs/actions/workflows/mac-ready.yml"
refused = os.environ.get("REFUSED")
if refused and any(a.startswith(refused) for a in args):
    sys.exit("HTTP 403")
runners = json.loads(os.environ["FAKE_RUNNERS"])
if "--paginate" in args:
    assert args[2] == "orgs/dolphin-labs-hq/actions/runners?per_page=100"
    for r in runners:
        print(f"{r['id']}\t{r['name']}\t{','.join(l.lower() for l in r['labels'])}")
elif args[1].startswith(CHECK + "/runs?"):
    # The script's own filter over what GitHub would answer, newest first.
    assert args[1] == CHECK + "/runs?branch=main&event=workflow_dispatch&per_page=100"
    sys.exit(subprocess.run(["jq", "-r", args[3]], input=os.environ["FAKE_CHECKS"], text=True).returncode)
else:
    print(" ".join(args[1:]), file=open(os.environ["CALLS"], "a"))
'''


def runner(id, name, *labels):
    return {"id": id, "name": name, "labels": ["self-hosted", "macOS", *labels]}


def check(name, label, conclusion="success", hours=1, status="completed"):
    at = datetime.now(timezone.utc) - timedelta(hours=hours)
    return {"display_title": f"mac ready {name} {label}", "status": status, "conclusion": conclusion,
            "created_at": at.strftime("%Y-%m-%dT%H:%M:%SZ"), "html_url": f"https://example.com/{name}/{label}"}


def add(id, label):
    return f"-X POST orgs/dolphin-labs-hq/actions/runners/{id}/labels -f labels[]={label} --silent"


def start(name, label):
    return ("-X POST repos/dolphin-labs-hq/dolphin-labs/actions/workflows/mac-ready.yml/dispatches -f ref=main "
            f"-f inputs[runner]={name} -f inputs[label]={label} --silent")


class SimulatorListeners(unittest.TestCase):
    def run_script(self, runners, *args, checks=(), refused=""):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp, "bin")
            bin_dir.mkdir()
            gh = bin_dir / "gh"
            gh.write_text(FAKE)
            gh.chmod(0o755)
            calls = Path(tmp, "calls")
            env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", FAKE_RUNNERS=json.dumps(runners),
                       FAKE_CHECKS=json.dumps({"workflow_runs": list(checks)}), REFUSED=refused,
                       CALLS=str(calls))
            result = subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True)
            return result, calls.read_text().splitlines() if calls.exists() else []

    # As they are live on 2026-12-22, with macrun-unit-17 joining macrun-unit-06 in ios-pool, ios-fast and ios-audio.
    RIGHT = [
        runner(717, "mini-4", "gww-ios", "mini", "ios-pool", "mini-simulator", "ios-simulator", "ios-queue", "tart-vm",
               "ios-audio", "ios-fast"),
        runner(703, "mini-3", "gww-ios", "ios-simulator", "ios-queue", "tart-vm", "ios-fast"),
        runner(318, "macbook-kidsports-1", "macbook", "ios-simulator", "ios-pool", "ios-queue"),
        runner(940, "macrun-unit-06", "ios-pool", "ios-queue", "ios-simulator", "macrun-unit-06", "bare-metal", "ios-audio", "ios-fast"),
        runner(941, "macrun-unit-17", "ios-pool", "ios-queue", "ios-simulator", "macrun-unit-17", "bare-metal", "ios-audio", "ios-fast"),
        runner(801, "air-1", "air", "tart-vm", "ios-pool", "ios-queue", "ios-simulator"),
    ]

    def test_already_right_changes_nothing(self):
        result, calls = self.run_script(self.RIGHT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [])
        for label in ("ios-simulator", "ios-pool", "ios-queue", "ios-fast", "ios-audio"):
            self.assertIn(f"{label}: on ", result.stdout)

    def test_a_re_registration_that_dropped_the_hand_added_labels_gets_them_back(self):
        # #1361/#1374 + 2026-12-31 NVMe/Xcode 27B52 return: macbook-kidsports-1 came back with `macbook` alone and gets
        # ios-simulator, ios-pool and ios-queue back (not ios-fast or ios-audio). A re-registered macrun-unit-06 gets
        # ios-simulator, ios-pool, ios-queue, ios-fast and ios-audio back.
        runners = [dict(r) for r in self.RIGHT]
        runners[2] = runner(318, "macbook-kidsports-1", "macbook")
        runners[3] = runner(940, "macrun-unit-06", "macrun-unit-06", "bare-metal")
        result, calls = self.run_script(runners, checks=[
            check("macbook-kidsports-1", label) for label in ("ios-simulator", "ios-pool", "ios-queue")] + [
            check("macrun-unit-06", label) for label in ("ios-simulator", "ios-pool", "ios-queue", "ios-fast", "ios-audio")])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [
            "-X POST orgs/dolphin-labs-hq/actions/runners/318/labels -f labels[]=ios-simulator --silent",
            "-X POST orgs/dolphin-labs-hq/actions/runners/940/labels -f labels[]=ios-simulator --silent",
            "-X POST orgs/dolphin-labs-hq/actions/runners/318/labels -f labels[]=ios-pool --silent",
            "-X POST orgs/dolphin-labs-hq/actions/runners/940/labels -f labels[]=ios-pool --silent",
            "-X POST orgs/dolphin-labs-hq/actions/runners/318/labels -f labels[]=ios-queue --silent",
            "-X POST orgs/dolphin-labs-hq/actions/runners/940/labels -f labels[]=ios-queue --silent",
            "-X POST orgs/dolphin-labs-hq/actions/runners/940/labels -f labels[]=ios-fast --silent",
            "-X POST orgs/dolphin-labs-hq/actions/runners/940/labels -f labels[]=ios-audio --silent",
        ])

    def test_removes_a_managed_label_from_any_runner_not_listed_for_it(self):
        runners = [dict(r) for r in self.RIGHT]
        # mini-3 never carries ios-pool: it is reserved for merge queue batches, so no pull request's pool job may take
        # it (mac-vm-setup.sh QUEUE_RUNNER). macbook-kidsports-1 carries ios-pool/ios-queue/ios-simulator, not ios-fast.
        # The signing runner takes no pool job.
        runners[1] = runner(703, "mini-3", "gww-ios", "ios-simulator", "ios-queue", "tart-vm", "ios-fast", "ios-pool")
        runners[2] = runner(318, "macbook-kidsports-1", "macbook", "ios-pool", "ios-queue", "ios-simulator", "ios-fast")
        runners.append(runner(331, "air-sign-1", "gww-signing", "ios-simulator", "iOS-Audio"))
        runners.append(runner(702, "mini-2", "ios-fast"))
        result, calls = self.run_script(runners)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [
            "-X DELETE orgs/dolphin-labs-hq/actions/runners/331/labels/ios-simulator --silent",
            "-X DELETE orgs/dolphin-labs-hq/actions/runners/703/labels/ios-pool --silent",
            "-X DELETE orgs/dolphin-labs-hq/actions/runners/318/labels/ios-fast --silent",
            "-X DELETE orgs/dolphin-labs-hq/actions/runners/702/labels/ios-fast --silent",
            "-X DELETE orgs/dolphin-labs-hq/actions/runners/331/labels/ios-audio --silent",
        ])

    def without(self, *labels, own=("macrun-unit-06",)):
        """RIGHT, but macrun-unit-06 lacks these labels."""
        rest = [l for l in ("ios-pool", "ios-queue", "ios-simulator", "ios-fast", "ios-audio") if l not in labels]
        return [runner(940, "macrun-unit-06", *own, *rest) if r["name"] == "macrun-unit-06" else r for r in self.RIGHT]

    def test_a_mac_never_checked_is_checked_and_gets_no_label_yet(self):
        result, calls = self.run_script(self.without("ios-simulator", "ios-fast"))
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(calls, [start("macrun-unit-06", "ios-simulator"), start("macrun-unit-06", "ios-fast")])
        self.assertIn("run this again", result.stderr)

    def test_the_check_asks_for_the_mac_by_its_own_name_which_it_gets_once(self):
        _, calls = self.run_script(self.without("ios-simulator", "ios-fast", own=()))
        self.assertEqual(calls, [add(940, "macrun-unit-06"), start("macrun-unit-06", "ios-simulator"),
                                 start("macrun-unit-06", "ios-fast")])

    def test_only_a_recent_pass_for_that_mac_and_that_label_counts(self):
        ours = ("macrun-unit-06", "ios-simulator")
        for why, checks in {
            "another label's": [check("macrun-unit-06", "ios-pool")],
            "another Mac's": [check("macrun-unit-17", "ios-simulator"), check("macrun-unit-061", "ios-simulator")],
            "a day old": [check(*ours, hours=25)],
            "a failure after it": [check(*ours, "failure"), check(*ours, hours=2)],
            "cancelled": [check(*ours, "cancelled")],
        }.items():
            result, calls = self.run_script(self.without("ios-simulator"), checks=checks)
            self.assertEqual((result.returncode, calls), (3, [start(*ours)]), why)
        self.assertIn("ended in cancelled: https://example.com/macrun-unit-06/ios-simulator", result.stdout)

    def test_a_pass_after_a_failure_gives_the_label(self):
        ours = ("macrun-unit-06", "ios-simulator")
        result, calls = self.run_script(self.without("ios-simulator"), checks=[check(*ours), check(*ours, "failure", 2)])
        self.assertEqual((result.returncode, calls), (0, [add(940, "ios-simulator")]))

    def test_a_check_still_going_is_not_started_twice(self):
        for status in ("queued", "in_progress"):
            result, calls = self.run_script(self.without("ios-simulator"), checks=[
                check("macrun-unit-06", "ios-simulator", None, status=status)])
            self.assertEqual((result.returncode, calls), (3, []))
            self.assertIn("its check has not ended: https://example.com/", result.stdout)

    def test_a_mac_registered_again_while_its_check_waits_gets_its_own_name_back(self):
        # The waiting check asks for the Mac by that label: without it, it never finds the Mac, and no other is started.
        for status in ("queued", "in_progress"):
            waits = [check("macrun-unit-06", label, None, status=status) for label in ("ios-simulator", "ios-fast")]
            result, calls = self.run_script(self.without("ios-simulator", "ios-fast", own=()), checks=waits)
            self.assertEqual((result.returncode, calls), (3, [add(940, "macrun-unit-06")]), status)
            self.assertIn("its check has not ended: https://example.com/", result.stdout)

    def test_a_wrong_label_goes_at_once_while_another_waits(self):
        runners = self.without("ios-simulator")
        runners[1] = runner(703, "mini-3", "ios-simulator", "ios-fast", "ios-pool")
        result, calls = self.run_script(runners)
        self.assertEqual(result.returncode, 3)
        self.assertIn("-X DELETE orgs/dolphin-labs-hq/actions/runners/703/labels/ios-pool --silent", calls)

    def test_when_github_refuses_the_list_or_the_start_no_label_is_given(self):
        for refused in ("repos/dolphin-labs-hq/dolphin-labs/actions/workflows/mac-ready.yml/runs",
                        "repos/dolphin-labs-hq/dolphin-labs/actions/workflows/mac-ready.yml/dispatches"):
            result, calls = self.run_script(self.without("ios-simulator"), refused=refused)
            self.assertEqual((result.returncode, calls), (1, []), refused)
            self.assertIn("no label was given", result.stderr)

    def test_a_check_that_cannot_be_started_does_not_keep_a_wrong_label_on(self):
        # The wrong label is a later one in the list than the one that waits for a check.
        runners = self.without("ios-simulator")
        runners[1] = runner(703, "mini-3", "ios-simulator", "ios-fast", "ios-pool")
        for refused in ("actions/workflows/mac-ready.yml/runs", "actions/workflows/mac-ready.yml/dispatches"):
            result, calls = self.run_script(runners, refused="repos/dolphin-labs-hq/dolphin-labs/" + refused)
            self.assertEqual((result.returncode, calls),
                             (1, ["-X DELETE orgs/dolphin-labs-hq/actions/runners/703/labels/ios-pool --silent"]), refused)

    def test_it_never_touches_a_label_it_does_not_manage(self):
        runners = [dict(r) for r in self.RIGHT]
        runners[0] = runner(717, "mini-4", "ios-pool", "ios-queue", "ios-simulator", "ios-audio", "ios-fast")  # gww-ios, mini... gone
        result, calls = self.run_script(runners)
        self.assertEqual(calls, [])

    def test_mac_vm_setup_registers_the_minis_with_the_same_managed_labels(self):
        # mac-vm-setup.sh brings mini-3's and mini-4's labels to its own lists after each registration; the two
        # scripts must not fight over a managed label.
        setup = SCRIPT.with_name("mac-vm-setup.sh").read_text()
        var = dict(re.findall(r"^([A-Z_]+)=([^\s#]+)", setup, re.M))

        def expand(value):
            return re.sub(r"\$([A-Z_]+)", lambda m: var[m.group(1)], value).split(",")

        mini4 = set(expand(var["CI_LABELS"])) | {var["AUDIO_LABEL"], var["SHARED_SIMULATOR_LABEL"]}
        mini3 = set(expand(var["QUEUE_LABELS"]))
        managed = {}
        for label, holders in re.findall(r'^  "([a-z-]+):([^"]+)"$', SCRIPT.read_text(), re.M):
            managed[label] = holders.split()
        self.assertEqual(sorted(managed), ["ios-audio", "ios-fast", "ios-pool", "ios-queue", "ios-simulator"])
        for label, holders in managed.items():
            self.assertEqual(label in mini4, "mini-4" in holders, label)
            self.assertEqual(label in mini3, "mini-3" in holders, label)

    def test_a_missing_or_doubled_listener_changes_nothing(self):
        for runners in (
            [runner(717, "mini-4"), runner(703, "mini-3"), runner(940, "macrun-unit-06")],
            [runner(717, "mini-4"), runner(703, "mini-3"), runner(318, "macbook-kidsports-1"), runner(319, "macbook-kidsports-1"),
             runner(940, "macrun-unit-06")],
        ):
            result, calls = self.run_script(runners)
            self.assertEqual(result.returncode, 1)
            self.assertIn("macbook-kidsports-1 is registered", result.stderr)
            self.assertEqual(calls, [])
        # The rented Mac missing changes nothing either.
        result, calls = self.run_script([runner(717, "mini-4"), runner(703, "mini-3"), runner(318, "macbook-kidsports-1")])
        self.assertEqual(result.returncode, 1)
        self.assertIn("macrun-unit-06 is registered 0 times", result.stderr)
        self.assertEqual(calls, [])
        # Nor the Air's: register air-1 with mac-vm-setup.sh air-ci --runners first.
        result, calls = self.run_script([runner(717, "mini-4"), runner(703, "mini-3"), runner(318, "macbook-kidsports-1"),
                                         runner(940, "macrun-unit-06"), runner(941, "macrun-unit-17")])
        self.assertEqual(result.returncode, 1)
        self.assertIn("air-1 is registered 0 times", result.stderr)
        self.assertEqual(calls, [])

    def test_a_dry_run_says_and_does_not_change(self):
        result, calls = self.run_script([runner(717, "mini-4"), runner(703, "mini-3"), runner(318, "macbook-kidsports-1"),
                                         runner(940, "macrun-unit-06"), runner(941, "macrun-unit-17"), runner(801, "air-1")], "--dry-run", checks=[
            check(name, label) for name in ("mini-4", "mini-3", "macbook-kidsports-1", "macrun-unit-06", "air-1")
            for label in ("ios-simulator", "ios-pool", "ios-queue", "ios-fast", "ios-audio")])
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(calls, [])
        self.assertIn("mini-4: add ios-simulator", result.stdout)
        self.assertIn("mini-3: add ios-fast", result.stdout)
        self.assertIn("macbook-kidsports-1: add ios-simulator", result.stdout)
        self.assertIn("macbook-kidsports-1: add ios-pool", result.stdout)
        self.assertIn("macbook-kidsports-1: add ios-queue", result.stdout)
        self.assertNotIn("macbook-kidsports-1: add ios-fast", result.stdout)
        self.assertIn("macrun-unit-06: add ios-pool", result.stdout)
        self.assertIn("macrun-unit-17: no ios-pool yet, check it first", result.stdout)
        self.assertIn("air-1: add ios-pool", result.stdout)
        self.assertIn("air-1: add ios-queue", result.stdout)
        self.assertIn("macrun-unit-06: add ios-audio", result.stdout)
        self.assertIn("macrun-unit-17: no ios-audio yet, check it first", result.stdout)

    def test_anything_else_is_refused(self):
        result, _ = self.run_script([], "--now")
        self.assertEqual(result.returncode, 2)


if __name__ == "__main__":
    unittest.main(buffer=True)
