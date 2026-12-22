#!/usr/bin/env python3
"""bare-metal-runners.sh with a fake gh: the bare-metal label on exactly the non-VM Macs (#1245)."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).with_name("bare-metal-runners.sh")
FAKE = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
assert args[0] == "api"
runners = json.loads(os.environ["FAKE_RUNNERS"])
if "--paginate" in args:
    assert args[2] == "orgs/dolphin-labs-hq/actions/runners?per_page=100"
    for r in runners:
        has = lambda l: "true" if l in r["labels"] else "false"
        print(f"{r['id']}\t{r['name']}\t{has('bare-metal')}\t{has('tart-vm')}")
else:
    print(" ".join(args[1:]), file=open(os.environ["CALLS"], "a"))
'''


def runner(id, name, *labels):
    return {"id": id, "name": name, "labels": ["self-hosted", "macOS", *labels]}


POOL = [runner(316, "mini-3", "ios-queue", "tart-vm"), runner(317, "mini-4", "ios-pool", "tart-vm"),
        runner(318, "macbook-kidsports-1", "ios-pool", "macbook")]


class BareMetalRunners(unittest.TestCase):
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

    def test_adds_the_label_to_the_rented_mac_only(self):
        result, calls = self.run_script(POOL + [runner(16362, "macrun-unit-06", "ios-pool"),
                                                runner(16363, "macrun-unit-17", "ios-pool")])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [
            "-X POST orgs/dolphin-labs-hq/actions/runners/16362/labels -f labels[]=bare-metal --silent",
            "-X POST orgs/dolphin-labs-hq/actions/runners/16363/labels -f labels[]=bare-metal --silent",
        ])

    def test_removes_it_from_every_vm_including_one_without_tart_vm(self):
        # macbook-kidsports-1 is a VM that kid-sports-highlights registers, without tart-vm: not a holder either.
        result, calls = self.run_script([runner(316, "mini-3", "tart-vm", "bare-metal"),
                                         runner(318, "macbook-kidsports-1", "bare-metal"),
                                         runner(16362, "macrun-unit-06", "bare-metal"),
                                         runner(16363, "macrun-unit-17", "bare-metal")])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, ["-X DELETE orgs/dolphin-labs-hq/actions/runners/316/labels/bare-metal --silent",
                                 "-X DELETE orgs/dolphin-labs-hq/actions/runners/318/labels/bare-metal --silent"])

    def test_already_right_changes_nothing(self):
        result, calls = self.run_script(POOL + [runner(16362, "macrun-unit-06", "bare-metal"),
                                                runner(16363, "macrun-unit-17", "bare-metal")])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [])
        self.assertIn("as it should be", result.stdout)

    def test_a_holder_that_is_a_vm_missing_or_doubled_changes_nothing(self):
        for runners, message in (
            (POOL + [runner(16362, "macrun-unit-06", "tart-vm"), runner(16363, "macrun-unit-17")], "carries tart-vm"),
            (POOL + [runner(16362, "macrun-unit-06")], "registered 0 times"),
            (POOL + [runner(16362, "macrun-unit-06"), runner(16364, "macrun-unit-06"), runner(16363, "macrun-unit-17")], "registered 2 times"),
        ):
            result, calls = self.run_script(runners)
            self.assertEqual(result.returncode, 1)
            self.assertIn(message, result.stderr)
            self.assertEqual(calls, [])

    def test_a_dry_run_says_and_does_not_change(self):
        result, calls = self.run_script(POOL + [runner(16362, "macrun-unit-06"), runner(16363, "macrun-unit-17")], "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [])
        self.assertIn("macrun-unit-06: add bare-metal", result.stdout)
        self.assertIn("macrun-unit-17: add bare-metal", result.stdout)

    def test_anything_else_is_refused(self):
        result, _ = self.run_script([], "--now")
        self.assertEqual(result.returncode, 2)


if __name__ == "__main__":
    unittest.main(buffer=True)
