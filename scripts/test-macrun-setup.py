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
GUARD_SCRIPT = Path(__file__).with_name("macrun-fseventsd-guard.sh")
VM_SETUP = Path(__file__).with_name("mac-vm-setup.sh")

FAKE_SSH = r'''#!/usr/bin/env python3
import json, os, sys
log = os.environ["SSH_LOG"]
stdin = sys.stdin.read()
with open(log, "a") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "stdin": stdin}) + "\n")
cmd = " ".join(sys.argv[1:])
if "mktemp /tmp/install-fseventsd-guard" in cmd:
    print("/tmp/install-fseventsd-guard.TEST123")
if "sudo -n true" in cmd and os.environ.get("FAIL_SUDO_N") == "1":
    sys.exit(1)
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
    def run_script(self, args, *, fail_verify=False, runners=None, env_extra=None, stdin_text=""):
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
            result = subprocess.run(["bash", str(SCRIPT), *args], env=env, input=stdin_text, capture_output=True, text=True)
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
        self.assertIn("/usr/local/libexec/fseventsd-guard.sh", ssh_calls[1]["stdin"])
        self.assertIn("/Library/LaunchDaemons/com.dolphinlabs.fseventsd-guard.plist", ssh_calls[1]["stdin"])
        self.assertEqual(gh_calls, [])

    def test_install_fseventsd_guard_stages_launchdaemon_and_keeps_sudo_secret_off_argv(self):
        result, ssh_calls, gh_calls = self.run_script(
            ["macrun-unit-06", "runner@100.88.71.75", "--install-fseventsd-guard"],
            env_extra={"MACRUN_SUDO_STDIN": "1"},
            stdin_text="FAKE_SUDO_PASS\n",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(gh_calls, [])
        self.assertEqual(len(ssh_calls), 3)
        self.assertIn("mktemp /tmp/install-fseventsd-guard", " ".join(ssh_calls[0]["argv"]))
        staged = ssh_calls[1]["stdin"]
        self.assertIn("com.dolphinlabs.fseventsd-guard.plist", staged)
        self.assertIn("/usr/local/libexec/fseventsd-guard.sh", staged)
        self.assertIn("plutil -lint /Library/LaunchDaemons/com.dolphinlabs.fseventsd-guard.plist", staged)
        self.assertIn("launchctl bootstrap system /Library/LaunchDaemons/com.dolphinlabs.fseventsd-guard.plist", staged)
        exec_cmd = " ".join(ssh_calls[2]["argv"])
        self.assertIn("sudo -S -p '' /bin/bash '/tmp/install-fseventsd-guard.TEST123'", exec_cmd)
        self.assertIn("rm -f '/tmp/install-fseventsd-guard.TEST123'", exec_cmd)
        self.assertEqual(ssh_calls[2]["stdin"], "FAKE_SUDO_PASS\n")
        self.assertNotIn("FAKE_SUDO_PASS", exec_cmd)
        self.assertNotIn("FAKE_SUDO_PASS", staged)

    def test_install_fseventsd_guard_uses_sudo_n_when_available(self):
        result, ssh_calls, _ = self.run_script(
            ["macrun-unit-17", "runner@100.79.165.111", "--install-fseventsd-guard"]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(ssh_calls), 4)
        self.assertIn("sudo -n true", " ".join(ssh_calls[2]["argv"]))
        self.assertIn("sudo -n /bin/bash '/tmp/install-fseventsd-guard.TEST123'", " ".join(ssh_calls[3]["argv"]))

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


class FseventsdGuardTests(unittest.TestCase):
    def run_guard(self, *, pid="109", rss_kib="6880", top_mem="3824K", top_cmprs="0B", threshold_mib="512"):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp, "bin")
            bin_dir.mkdir()
            kill_log = Path(tmp, "killall.log")
            guard_log = Path(tmp, "guard.log")

            stubs = {
                "pgrep": f"#!/bin/sh\n[ -n '{pid}' ] && printf '%s\\n' '{pid}' || exit 1\n",
                "ps": f"#!/bin/sh\nprintf '  %s\\n' '{rss_kib}'\n",
                "top": f"#!/bin/sh\nprintf 'PID    MEM   CMPRS\\n%s  %s %s\\n' '{pid}' '{top_mem}' '{top_cmprs}'\n",
                "killall": f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{kill_log}'\n",
                "logger": "#!/bin/sh\nexit 0\n",
            }
            for name, body in stubs.items():
                p = bin_dir / name
                p.write_text(body)
                p.chmod(0o755)

            env = dict(
                os.environ,
                PATH=f"{bin_dir}:{os.environ['PATH']}",
                FSEVENTSD_GUARD_MAX_MIB=threshold_mib,
                FSEVENTSD_GUARD_LOG=str(guard_log),
            )
            result = subprocess.run(["bash", str(GUARD_SCRIPT)], env=env, capture_output=True, text=True, timeout=10)
            kills = kill_log.read_text().splitlines() if kill_log.exists() else []
            logs = guard_log.read_text().splitlines() if guard_log.exists() else []
            return result, kills, logs

    def test_healthy_fseventsd_is_left_alone(self):
        result, kills, logs = self.run_guard(pid="82596", rss_kib="6880", top_mem="3824K", top_cmprs="0B")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(kills, [])
        self.assertEqual(logs, [])

    def test_restarts_when_compressed_memory_leaks_even_with_low_rss(self):
        # Mirrors macrun-unit-06 (#1725) where fseventsd leaked 15G into the compressor.
        result, kills, logs = self.run_guard(pid="109", rss_kib="65536", top_mem="128M", top_cmprs="15G+")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(kills, ["fseventsd"])
        self.assertEqual(len(logs), 1)
        self.assertIn("pid=109", logs[0])
        self.assertIn("cmprs=15G+", logs[0])

    def test_restarts_when_rss_exceeds_threshold(self):
        result, kills, logs = self.run_guard(pid="109", rss_kib="600000", top_mem="400M", top_cmprs="0B")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(kills, ["fseventsd"])
        self.assertEqual(len(logs), 1)

    def test_restarts_when_mem_plus_cmprs_crosses_threshold(self):
        result, kills, logs = self.run_guard(pid="109", rss_kib="300000", top_mem="300M", top_cmprs="250M")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(kills, ["fseventsd"])
        self.assertEqual(len(logs), 1)

    def test_missing_fseventsd_exits_cleanly(self):
        result, kills, logs = self.run_guard(pid="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(kills, [])
        self.assertEqual(logs, [])


if __name__ == "__main__":
    unittest.main(buffer=True)
