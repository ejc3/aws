#!/usr/bin/env python3
"""simulator-listeners.sh with a fake gh: each managed label (ios-simulator, ios-pool, ios-fast, ios-audio) on exactly the
runners its MANAGED entry names (#1364)."""

import re

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).with_name("simulator-listeners.sh")
FAKE = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
assert args[0] == "api"
runners = json.loads(os.environ["FAKE_RUNNERS"])
if "--paginate" in args:
    assert args[2] == "orgs/dolphin-labs-hq/actions/runners?per_page=100"
    for r in runners:
        print(f"{r['id']}\t{r['name']}\t{','.join(l.lower() for l in r['labels'])}")
else:
    print(" ".join(args[1:]), file=open(os.environ["CALLS"], "a"))
'''


def runner(id, name, *labels):
    return {"id": id, "name": name, "labels": ["self-hosted", "macOS", *labels]}


class SimulatorListeners(unittest.TestCase):
    def run_script(self, runners, *args):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp, "bin")
            bin_dir.mkdir()
            gh = bin_dir / "gh"
            gh.write_text(FAKE)
            gh.chmod(0o755)
            calls = Path(tmp, "calls")
            env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", FAKE_RUNNERS=json.dumps(runners),
                       CALLS=str(calls))
            result = subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True)
            return result, calls.read_text().splitlines() if calls.exists() else []

    # As they should be on 2026-12-22: macrun-unit-17 in ios-pool alone until it can run a simulator job.
    RIGHT = [
        runner(717, "mini-4", "gww-ios", "mini", "ios-pool", "mini-simulator", "ios-simulator", "ios-queue", "tart-vm",
               "ios-audio", "ios-fast"),
        runner(703, "mini-3", "gww-ios", "ios-simulator", "ios-queue", "tart-vm", "ios-fast"),
        runner(318, "macbook-kidsports-1", "macbook", "ios-simulator"),
        runner(940, "macrun-unit-06", "ios-pool", "ios-simulator", "macrun-unit-06", "bare-metal", "ios-audio", "ios-fast"),
        runner(941, "macrun-unit-17", "ios-pool", "macrun-unit-17", "bare-metal"),
        runner(801, "air-1", "air", "tart-vm", "ios-pool", "ios-simulator"),
    ]

    def test_already_right_changes_nothing(self):
        result, calls = self.run_script(self.RIGHT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [])
        for label in ("ios-simulator", "ios-pool", "ios-fast", "ios-audio"):
            self.assertIn(f"{label}: on ", result.stdout)

    def test_a_re_registration_that_dropped_the_hand_added_labels_gets_them_back(self):
        # #1361/#1374: macbook-kidsports-1 came back with `macbook` alone and gets ios-simulator back (not ios-pool,
        # retired from heavyweight jobs in #1374). A re-registered macrun-unit-06 gets ios-simulator, ios-pool,
        # ios-fast and ios-audio back.
        runners = [dict(r) for r in self.RIGHT]
        runners[2] = runner(318, "macbook-kidsports-1", "macbook")
        runners[3] = runner(940, "macrun-unit-06", "macrun-unit-06", "bare-metal")
        result, calls = self.run_script(runners)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [
            "-X POST orgs/dolphin-labs-hq/actions/runners/318/labels -f labels[]=ios-simulator --silent",
            "-X POST orgs/dolphin-labs-hq/actions/runners/940/labels -f labels[]=ios-simulator --silent",
            "-X POST orgs/dolphin-labs-hq/actions/runners/940/labels -f labels[]=ios-pool --silent",
            "-X POST orgs/dolphin-labs-hq/actions/runners/940/labels -f labels[]=ios-fast --silent",
            "-X POST orgs/dolphin-labs-hq/actions/runners/940/labels -f labels[]=ios-audio --silent",
        ])

    def test_removes_a_managed_label_from_any_runner_not_listed_for_it(self):
        runners = [dict(r) for r in self.RIGHT]
        # mini-3 never carries ios-pool: it is reserved for merge queue batches, so no pull request's pool job may take
        # it (mac-vm-setup.sh QUEUE_RUNNER). macbook-kidsports-1 never carries ios-pool (#1374: retired from heavyweight
        # jobs). The signing runner takes no pool job.
        runners[1] = runner(703, "mini-3", "gww-ios", "ios-simulator", "ios-queue", "tart-vm", "ios-fast", "ios-pool")
        runners[2] = runner(318, "macbook-kidsports-1", "macbook", "ios-pool", "ios-simulator")
        runners.append(runner(331, "air-sign-1", "gww-signing", "ios-simulator", "iOS-Audio"))
        runners.append(runner(702, "mini-2", "ios-fast"))
        result, calls = self.run_script(runners)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [
            "-X DELETE orgs/dolphin-labs-hq/actions/runners/331/labels/ios-simulator --silent",
            "-X DELETE orgs/dolphin-labs-hq/actions/runners/703/labels/ios-pool --silent",
            "-X DELETE orgs/dolphin-labs-hq/actions/runners/318/labels/ios-pool --silent",
            "-X DELETE orgs/dolphin-labs-hq/actions/runners/702/labels/ios-fast --silent",
            "-X DELETE orgs/dolphin-labs-hq/actions/runners/331/labels/ios-audio --silent",
        ])

    def test_a_mac_not_set_up_for_simulator_jobs_loses_their_labels(self):
        runners = [dict(r) for r in self.RIGHT]
        runners[4] = runner(941, "macrun-unit-17", "ios-pool", "ios-simulator", "bare-metal", "ios-audio", "ios-fast")
        result, calls = self.run_script(runners)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [
            f"-X DELETE orgs/dolphin-labs-hq/actions/runners/941/labels/{label} --silent"
            for label in ("ios-simulator", "ios-fast", "ios-audio")])

    def test_it_never_touches_a_label_it_does_not_manage(self):
        runners = [dict(r) for r in self.RIGHT]
        runners[0] = runner(717, "mini-4", "ios-pool", "ios-simulator", "ios-audio", "ios-fast")  # gww-ios, mini... gone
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
        self.assertEqual(sorted(managed), ["ios-audio", "ios-fast", "ios-pool", "ios-simulator"])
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
                                         runner(940, "macrun-unit-06"), runner(941, "macrun-unit-17"), runner(801, "air-1")], "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [])
        self.assertIn("mini-4: add ios-simulator", result.stdout)
        self.assertIn("mini-3: add ios-fast", result.stdout)
        self.assertIn("macbook-kidsports-1: add ios-simulator", result.stdout)
        self.assertNotIn("macbook-kidsports-1: add ios-pool", result.stdout)
        self.assertIn("macrun-unit-06: add ios-pool", result.stdout)
        self.assertIn("macrun-unit-17: add ios-pool", result.stdout)
        self.assertIn("air-1: add ios-pool", result.stdout)
        self.assertIn("macrun-unit-06: add ios-audio", result.stdout)
        self.assertNotIn("macrun-unit-17: add ios-audio", result.stdout)

    def test_anything_else_is_refused(self):
        result, _ = self.run_script([], "--now")
        self.assertEqual(result.returncode, 2)


if __name__ == "__main__":
    unittest.main(buffer=True)
