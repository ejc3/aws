#!/usr/bin/env python3
"""Offline tests for scripts/macrun-setup.sh: argument validation, Rust pin parity with mac-vm-setup.sh,
staged-only registration, preflight gating before register/promote, and stdin safety for installers."""

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).with_name("macrun-setup.sh")
VM_SETUP = Path(__file__).with_name("mac-vm-setup.sh")

FAKE_SSH = r'''#!/usr/bin/env python3
import json, os, sys
log = os.environ["SSH_LOG"]
stdin = sys.stdin.read()
with open(log, "a") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "stdin": stdin}) + "\n")
if os.environ.get("FAIL_VERIFY") == "1" and "VERIFY_OK" in stdin:
    print("FAIL: python3.12 missing from runner PATH", file=sys.stderr)
    sys.exit(1)
'''

FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ["GH_LOG"], "a") as fh:
    fh.write(" ".join(args) + "\n")
if "registration-token" in " ".join(args):
    print("FAKE_REG_TOKEN_1234567890")
elif "--paginate" in args:
    for r in json.loads(os.environ["FAKE_RUNNERS"]):
        if r["name"] == os.environ["TARGET_UNIT"]:
            print(f"{r['id']}\t{r['status']}")
'''


class MacRunSetupTests(unittest.TestCase):
    def run_script(self, args, *, fail_verify=False, runners=None, env_extra=None):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp, "bin")
            bin_dir.mkdir()
            for name, code in (("ssh", FAKE_SSH), ("gh", FAKE_GH)):
                p = bin_dir / name
                p.write_text(code)
                p.chmod(0o755)
            ssh_log = Path(tmp, "ssh.jsonl")
            gh_log = Path(tmp, "gh.log")
            env = dict(
                os.environ,
                PATH=f"{bin_dir}:{os.environ['PATH']}",
                SSH_LOG=str(ssh_log),
                GH_LOG=str(gh_log),
                FAIL_VERIFY="1" if fail_verify else "0",
                FAKE_RUNNERS=json.dumps(runners or []),
                TARGET_UNIT=args[0] if args else "",
            )
            if env_extra:
                env.update(env_extra)
            result = subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True)
            ssh_calls = [json.loads(line) for line in ssh_log.read_text().splitlines()] if ssh_log.exists() else []
            gh_calls = gh_log.read_text().splitlines() if gh_log.exists() else []
            return result, ssh_calls, gh_calls

    def test_pins_match_mac_vm_setup(self):
        vm = dict(re.findall(r"^([A-Z0-9_]+)=([^\s#]+)", VM_SETUP.read_text(), re.M))
        mr = dict(re.findall(r"^([A-Z0-9_]+)=([^\s#]+)", SCRIPT.read_text(), re.M))
        for key in ("RUST_CHANNEL", "RUSTUP_VERSION", "RUSTUP_SHA256", "RUST_TARGETS"):
            self.assertEqual(mr[key], vm[key], f"{key} drifted from mac-vm-setup.sh")

    def test_rejects_bad_arguments(self):
        for bad in (
            [],
            ["macrun-unit-17"],
            ["mini-4", "runner@100.79.165.111"],
            ["macrun-unit-17", "bad host"],
            ["macrun-unit-17", "runner@100.79.165.111", "--bogus"],
        ):
            result, ssh_calls, _ = self.run_script(bad)
            self.assertEqual(result.returncode, 2, bad)
            self.assertEqual(ssh_calls, [])

    def test_default_provisions_and_verifies_without_registering(self):
        result, ssh_calls, gh_calls = self.run_script(["macrun-unit-17", "runner@100.79.165.111"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(ssh_calls), 2)
        self.assertIn("python@3.12", ssh_calls[0]["stdin"])
        self.assertIn("brew install --quiet", ssh_calls[0]["stdin"])
        self.assertIn("</dev/null", ssh_calls[0]["stdin"])
        self.assertIn('xcodebuild -downloadPlatform iOS -buildVersion "23F77" </dev/null', ssh_calls[0]["stdin"])
        self.assertIn("env -i HOME=", ssh_calls[1]["stdin"])
        self.assertIn("python3.12 --version", ssh_calls[1]["stdin"])
        self.assertIn("xcrun simctl boot", ssh_calls[1]["stdin"])
        self.assertIn("0 valid identities found", ssh_calls[1]["stdin"])
        self.assertEqual(gh_calls, [])

    def test_verify_passes_only_the_xcode_the_jobs_are_pinned_to(self):
        # The part of the remote check that reads Xcode, run here with a stand-in xcodebuild.
        _, ssh_calls, _ = self.run_script(["macrun-unit-17", "runner@100.79.165.111", "--verify"])
        check = ssh_calls[0]["stdin"]
        part = check[check.index("fail() {"):].splitlines()[0] + "\n" + check[check.index("xcode=$("):check.index("read -r runtime_id")]
        for version, build, status, passes in (
            ("27.2", "27B52", 0, True),
            ("27.3", "27C47", 0, False),  # macrun-unit-17 on 2026-12-22
            ("27.2", "27B40", 0, False),
            ("27.2", "27B52", 1, False),
        ):
            fake = f"xcodebuild() {{ printf 'Xcode {version}\\nBuild version {build}\\n'; return {status}; }}\n"
            result = subprocess.run(["bash", "-euo", "pipefail", "-c", fake + part], capture_output=True, text=True)
            self.assertEqual(result.returncode == 0, passes, (version, build, status, result.stderr))
            if not passes:
                self.assertIn("FAIL: ", result.stderr)

    def test_register_verifies_first_and_stages_with_unit_label_only(self):
        result, ssh_calls, gh_calls = self.run_script(["macrun-unit-17", "runner@100.79.165.111", "--register"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(ssh_calls), 2)
        self.assertEqual(len(gh_calls), 1)
        self.assertIn("registration-token", gh_calls[0])
        reg_cmd = " ".join(ssh_calls[1]["argv"])
        self.assertIn("--labels macrun-unit-17", reg_cmd)
        for pool_label in ("ios-pool", "ios-simulator", "ios-fast", "ios-audio", "bare-metal"):
            self.assertNotIn(pool_label, reg_cmd)
        # Token travels on stdin, never in ssh argv.
        self.assertEqual(ssh_calls[1]["stdin"].strip(), "FAKE_REG_TOKEN_1234567890")
        self.assertNotIn("FAKE_REG_TOKEN_1234567890", reg_cmd)

    def test_register_and_promote_refuse_when_verify_fails(self):
        for mode in ("--register", "--promote"):
            result, ssh_calls, gh_calls = self.run_script(
                ["macrun-unit-17", "runner@100.79.165.111", mode], fail_verify=True
            )
            self.assertNotEqual(result.returncode, 0, mode)
            self.assertEqual(len(ssh_calls), 1)
            self.assertEqual(gh_calls, [])

    def test_promote_requires_online_runner_and_adds_pool_labels(self):
        result, _, gh_calls = self.run_script(
            ["macrun-unit-17", "runner@100.79.165.111", "--promote"],
            runners=[{"id": 1700, "name": "macrun-unit-17", "status": "offline"}],
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not online", result.stderr)
        self.assertEqual(len(gh_calls), 1)

        result, _, gh_calls = self.run_script(
            ["macrun-unit-17", "runner@100.79.165.111", "--promote"],
            runners=[{"id": 1700, "name": "macrun-unit-17", "status": "online"}],
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(gh_calls), 2)
        for label in ("ios-pool", "ios-simulator", "ios-fast", "ios-audio", "bare-metal"):
            self.assertIn(f"labels[]={label}", gh_calls[1])


if __name__ == "__main__":
    unittest.main(buffer=True)
