#!/usr/bin/env python3
"""Offline tests for scripts/macrun-setup.sh: argument validation, Rust pin parity with mac-vm-setup.sh,
staged-only registration, preflight gating before register/promote, and stdin safety for installers."""

import base64
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).with_name("macrun-setup.sh")
GUARD_SCRIPT = Path(__file__).with_name("macrun-fseventsd-guard.sh")
HW_CHECK_SCRIPT = Path(__file__).with_name("macrun-hw-check.sh")
VM_SETUP = Path(__file__).with_name("mac-vm-setup.sh")

FAKE_SSH = r'''#!/usr/bin/env python3
import json, os, sys
log = os.environ["SSH_LOG"]
stdin = sys.stdin.read()
with open(log, "a") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "stdin": stdin}) + "\n")
cmd = " ".join(sys.argv[1:])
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

    def test_default_provisions_installs_guard_disables_spotlight_and_verifies_without_registering(self):
        result, ssh_calls, gh_calls = self.run_script(["macrun-unit-17", "runner@100.79.165.111"])
        self.assertEqual(result.returncode, 0, result.stderr)
        # provision, sudo -n check, install_fseventsd_guard, runner .metadata_never_index, sudo -n check, disable_spotlight, verify
        self.assertEqual(len(ssh_calls), 7)
        self.assertIn("python@3.12", ssh_calls[0]["stdin"])
        self.assertIn("brew install --quiet", ssh_calls[0]["stdin"])
        self.assertIn("</dev/null", ssh_calls[0]["stdin"])
        self.assertIn('xcodebuild -downloadPlatform iOS -buildVersion "23F77" </dev/null', ssh_calls[0]["stdin"])
        self.assertIn(".metadata_never_index", ssh_calls[0]["stdin"])
        self.assertIn("sudo -n true", " ".join(ssh_calls[1]["argv"]))
        self.assertIn("sudo -n /bin/bash -c ", " ".join(ssh_calls[2]["argv"]))
        self.assertIn("com.dolphinlabs.fseventsd-guard.plist", " ".join(ssh_calls[2]["argv"]))
        self.assertIn(".metadata_never_index", ssh_calls[3]["stdin"])
        self.assertNotIn("sudo", " ".join(ssh_calls[3]["argv"]))
        self.assertIn("sudo -n true", " ".join(ssh_calls[4]["argv"]))
        self.assertIn("sudo -n /bin/bash -c ", " ".join(ssh_calls[5]["argv"]))
        self.assertIn("/usr/bin/mdutil", " ".join(ssh_calls[5]["argv"]))
        self.assertIn("env -i HOME=", ssh_calls[6]["stdin"])
        self.assertIn("python3.12 --version", ssh_calls[6]["stdin"])
        self.assertIn("xcrun simctl boot", ssh_calls[6]["stdin"])
        self.assertIn("0 valid identities found", ssh_calls[6]["stdin"])
        self.assertIn("/usr/local/libexec/fseventsd-guard.sh", ssh_calls[6]["stdin"])
        self.assertIn("/Library/LaunchDaemons/com.dolphinlabs.fseventsd-guard.plist", ssh_calls[6]["stdin"])
        self.assertIn("/usr/bin/plutil -lint /Library/LaunchDaemons/com.dolphinlabs.fseventsd-guard.plist", ssh_calls[6]["stdin"])
        self.assertIn("/bin/launchctl print system/com.dolphinlabs.fseventsd-guard", ssh_calls[6]["stdin"])
        self.assertIn("/usr/bin/mdutil -s /System/Volumes/Data", ssh_calls[6]["stdin"])
        self.assertIn(".metadata_never_index", ssh_calls[6]["stdin"])
        self.assertEqual(gh_calls, [])

    def test_default_stdin_mode_reuses_password_for_both_root_steps_off_argv(self):
        result, ssh_calls, gh_calls = self.run_script(
            ["macrun-unit-06", "runner@100.88.71.75"],
            env_extra={"MACRUN_SUDO_STDIN": "1"},
            stdin_text="FAKE_SUDO_PASS\n",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(gh_calls, [])
        # provision, guard (root), runner .metadata_never_index, spotlight (root), verify
        self.assertEqual(len(ssh_calls), 5)
        for idx in (1, 3):
            exec_cmd = " ".join(ssh_calls[idx]["argv"])
            self.assertIn("sudo -k -S -p '' /bin/bash -c ", exec_cmd)
            self.assertEqual(ssh_calls[idx]["stdin"], "FAKE_SUDO_PASS\n")
            self.assertNotIn("FAKE_SUDO_PASS", exec_cmd)

    def test_disable_spotlight_marks_work_as_runner_and_disables_volume_as_root(self):
        result, ssh_calls, gh_calls = self.run_script(
            ["macrun-unit-06", "runner@100.88.71.75", "--disable-spotlight"],
            env_extra={"MACRUN_SUDO_STDIN": "1"},
            stdin_text="FAKE_SUDO_PASS\n",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(gh_calls, [])
        self.assertEqual(len(ssh_calls), 2)
        # First SSH runs as runner (never root) to place .metadata_never_index with symlink checks.
        self.assertNotIn("sudo", " ".join(ssh_calls[0]["argv"]))
        self.assertIn('! -L "$HOME/actions-runner/_work"', ssh_calls[0]["stdin"])
        self.assertIn('! -L "$HOME/actions-runner/_work/.metadata_never_index"', ssh_calls[0]["stdin"])
        self.assertIn(': > "$HOME/actions-runner/_work/.metadata_never_index"', ssh_calls[0]["stdin"])
        # Second SSH runs root mdutil commands with stdin password off argv and no writes to $HOME.
        exec_cmd = " ".join(ssh_calls[1]["argv"])
        self.assertIn("sudo -k -S -p '' /bin/bash -c ", exec_cmd)
        self.assertEqual(ssh_calls[1]["stdin"], "FAKE_SUDO_PASS\n")
        self.assertNotIn("FAKE_SUDO_PASS", exec_cmd)
        remote_cmd = ssh_calls[1]["argv"][-1]
        inner = remote_cmd.split("/bin/bash -c ", 1)[1].split("; rc=", 1)[0]
        decoded = subprocess.run(["bash", "-c", "printf '%s' " + inner], capture_output=True, text=True, check=True).stdout
        self.assertIn("exec </dev/null", decoded)
        self.assertIn("/usr/bin/mdutil -i off /System/Volumes/Data", decoded)
        self.assertIn("/usr/bin/mdutil -d /System/Volumes/Data", decoded)
        self.assertIn("/usr/bin/mdutil -s /System/Volumes/Data", decoded)
        self.assertIn('<<<"$status"', decoded)
        self.assertNotIn("actions-runner", decoded)
        self.assertNotIn("mdutil -E", decoded)
        self.assertNotIn("mdutil -X", decoded)

    def test_sudo_stdin_rejects_empty_and_accepts_password_without_trailing_newline(self):
        for empty_in in ("", "\n"):
            res, ssh_calls, _ = self.run_script(
                ["macrun-unit-06", "runner@100.88.71.75", "--install-fseventsd-guard"],
                env_extra={"MACRUN_SUDO_STDIN": "1"},
                stdin_text=empty_in,
            )
            self.assertNotEqual(res.returncode, 0, repr(empty_in))
            self.assertEqual(ssh_calls, [], repr(empty_in))

        res_no_nl, ssh_calls, _ = self.run_script(
            ["macrun-unit-06", "runner@100.88.71.75", "--install-fseventsd-guard"],
            env_extra={"MACRUN_SUDO_STDIN": "1"},
            stdin_text="FAKE_SUDO_PASS",
        )
        self.assertEqual(res_no_nl.returncode, 0, res_no_nl.stderr)
        self.assertEqual(len(ssh_calls), 1)
        self.assertEqual(ssh_calls[0]["stdin"], "FAKE_SUDO_PASS\n")

    def test_verify_spotlight_check_handles_multiline_mdutil_and_marker_symlinks(self):
        _, ssh_calls, _ = self.run_script(["macrun-unit-17", "runner@100.79.165.111", "--verify"])
        check = ssh_calls[0]["stdin"]
        snippet = (
            check[check.index("fail() {"):].splitlines()[0] + "\n"
            + check[check.index('echo "[verify] 7. Spotlight'):check.index("\nCHECK")]
        )
        # Replace macOS absolute binary paths with stubbed PATH lookups for offline Linux execution.
        snippet = snippet.replace("/usr/bin/mdutil", "mdutil").replace("/usr/bin/grep", "grep")

        cases = [
            ("/System/Volumes/Data:\n\tIndexing disabled.\n", 0, "file", True),
            ("/System/Volumes/Data:\n\tIndexing and searching disabled.\n\textra trailing line\n", 0, "file", True),
            ("/System/Volumes/Data:\n\tIndexing enabled.\n", 0, "file", False),
            ("Error: unknown indexing state.\n", 1, "file", False),
            ("/System/Volumes/Data:\n\tIndexing disabled.\n", 0, "missing", False),
            ("/System/Volumes/Data:\n\tIndexing disabled.\n", 0, "symlink", False),
        ]
        for md_out, md_rc, marker_kind, expected_ok in cases:
            with tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp, "home")
                work = home / "actions-runner" / "_work"
                work.mkdir(parents=True)
                marker = work / ".metadata_never_index"
                if marker_kind == "file":
                    marker.write_text("")
                elif marker_kind == "symlink":
                    target = Path(tmp, "target")
                    target.write_text("")
                    marker.symlink_to(target)
                bin_dir = Path(tmp, "bin")
                bin_dir.mkdir()
                md = bin_dir / "mdutil"
                md.write_text(f"#!/usr/bin/env bash\nprintf '%s' {json.dumps(md_out)}\nexit {md_rc}\n")
                md.chmod(0o755)
                env = dict(os.environ, HOME=str(home), PATH=f"{bin_dir}:{os.environ['PATH']}")
                res = subprocess.run(["bash", "-euo", "pipefail", "-c", snippet], env=env, capture_output=True, text=True)
                self.assertEqual(res.returncode == 0, expected_ok, (md_out, md_rc, marker_kind, res.stderr))

    def assert_valid_guard_installer_payload(self, installer_text):
        self.assertIn("exec </dev/null", installer_text)
        self.assertIn("export PATH=/usr/bin:/bin:/usr/sbin:/sbin", installer_text)
        self.assertIn("check_root_dir /usr/local", installer_text)
        self.assertIn("mktemp -d /var/tmp/fseventsd-guard.XXXXXX", installer_text)
        self.assertLess(
            installer_text.index('/usr/bin/plutil -lint "$stage/com.dolphinlabs.fseventsd-guard.plist"'),
            installer_text.index('mv -f "$stage/com.dolphinlabs.fseventsd-guard.plist"'),
        )
        self.assertLess(
            installer_text.index("/usr/local/libexec/fseventsd-guard.sh\n"),
            installer_text.index("/bin/launchctl bootstrap system /Library/LaunchDaemons/com.dolphinlabs.fseventsd-guard.plist"),
        )
        self.assertIn("while /bin/launchctl print system/com.dolphinlabs.fseventsd-guard", installer_text)
        # Decode embedded base64 payloads and verify exact script + valid plist XML.
        m_guard = re.search(r"printf '%s' '([A-Za-z0-9+/=]+)' \| /usr/bin/base64 -D > \"\$stage/fseventsd-guard\.sh\"", installer_text)
        m_plist = re.search(r"printf '%s' '([A-Za-z0-9+/=]+)' \| /usr/bin/base64 -D > \"\$stage/com\.dolphinlabs\.fseventsd-guard\.plist\"", installer_text)
        self.assertIsNotNone(m_guard)
        self.assertIsNotNone(m_plist)
        self.assertEqual(base64.b64decode(m_guard.group(1)), GUARD_SCRIPT.read_bytes())
        plist = plistlib.loads(base64.b64decode(m_plist.group(1)))
        self.assertEqual(plist["Label"], "com.dolphinlabs.fseventsd-guard")
        self.assertEqual(plist["ProgramArguments"], ["/usr/local/libexec/fseventsd-guard.sh"])
        self.assertEqual(plist["StartInterval"], 1800)
        self.assertEqual(plist["ProcessType"], "Standard")
        self.assertTrue(plist["RunAtLoad"])

    def test_install_fseventsd_guard_stdin_mode_avoids_tmp_script_and_keeps_sudo_secret_off_argv(self):
        result, ssh_calls, gh_calls = self.run_script(
            ["macrun-unit-06", "runner@100.88.71.75", "--install-fseventsd-guard"],
            env_extra={"MACRUN_SUDO_STDIN": "1"},
            stdin_text="FAKE_SUDO_PASS\n",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(gh_calls, [])
        self.assertEqual(len(ssh_calls), 1)
        exec_cmd = " ".join(ssh_calls[0]["argv"])
        self.assertIn("sudo -k -S -p '' /bin/bash -c ", exec_cmd)
        self.assertIn("sudo -k 2>/dev/null || true", exec_cmd)
        self.assertNotIn("/tmp/install-fseventsd-guard", exec_cmd)
        self.assertEqual(ssh_calls[0]["stdin"], "FAKE_SUDO_PASS\n")
        self.assertNotIn("FAKE_SUDO_PASS", exec_cmd)

    def test_install_fseventsd_guard_uses_sudo_n_when_available(self):
        result, ssh_calls, _ = self.run_script(
            ["macrun-unit-17", "runner@100.79.165.111", "--install-fseventsd-guard"]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(ssh_calls), 2)
        self.assertIn("sudo -n true", " ".join(ssh_calls[0]["argv"]))
        remote_cmd = ssh_calls[1]["argv"][-1]
        self.assertTrue(remote_cmd.startswith("sudo -n /bin/bash -c "))
        # Decode the printf-%q-escaped script using bash itself (exact remote shell behavior).
        decoded = subprocess.run(
            ["bash", "-c", "printf '%s' " + remote_cmd.removeprefix("sudo -n /bin/bash -c ")],
            capture_output=True, text=True, check=True,
        ).stdout
        self.assert_valid_guard_installer_payload(decoded)

    def test_install_fseventsd_guard_falls_back_to_interactive_tty_when_sudo_n_fails(self):
        result, ssh_calls, _ = self.run_script(
            ["macrun-unit-17", "runner@100.79.165.111", "--install-fseventsd-guard"],
            env_extra={"FAIL_SUDO_N": "1"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(ssh_calls), 2)
        self.assertIn("sudo -n true", " ".join(ssh_calls[0]["argv"]))
        self.assertIn("-tt", ssh_calls[1]["argv"])
        exec_cmd = " ".join(ssh_calls[1]["argv"])
        self.assertIn("sudo -k /bin/bash -c ", exec_cmd)
        self.assertNotIn("/tmp/install-fseventsd-guard", exec_cmd)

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
        for pool_label in ("ios-pool", "ios-queue", "ios-simulator", "ios-fast", "ios-audio", "bare-metal"):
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
        for label in ("ios-pool", "ios-queue", "ios-simulator", "ios-fast", "ios-audio", "bare-metal"):
            self.assertIn(f"labels[]={label}", gh_calls[1])


class FseventsdGuardTests(unittest.TestCase):
    def run_guard(self, *, pid="109", rss_kib="6880", top_mem="3824K", top_cmprs="0B", top_output=None, threshold_mib="512"):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp, "bin")
            bin_dir.mkdir()
            kill_log = Path(tmp, "kill.log")
            pgrep_log = Path(tmp, "pgrep.log")
            guard_log = Path(tmp, "guard.log")

            top_body = (
                f"#!/bin/sh\nprintf '%s' '{top_output}'\n"
                if top_output is not None
                else f"#!/bin/sh\nprintf 'PID    MEM   CMPRS\\n%s  %s %s\\n' '{pid}' '{top_mem}' '{top_cmprs}'\n"
            )
            stubs = {
                "pgrep": f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{pgrep_log}'\n[ -n '{pid}' ] && printf '%s\\n' '{pid}' || exit 1\n",
                "ps": f"#!/bin/sh\nprintf '  %s\\n' '{rss_kib}'\n",
                "top": top_body,
                "logger": "#!/bin/sh\nexit 0\n",
            }
            for name, body in stubs.items():
                p = bin_dir / name
                p.write_text(body)
                p.chmod(0o755)

            # Intercept bash's builtin `kill` by wrapping invocation with a shell function.
            wrapper = (
                f'kill() {{ printf "%s\\n" "$*" >> "{kill_log}"; }}\n'
                f'export -f kill\n'
                f'exec bash "{GUARD_SCRIPT}"\n'
            )
            env = dict(
                os.environ,
                PATH=f"{bin_dir}:{os.environ['PATH']}",
                FSEVENTSD_GUARD_MAX_MIB=threshold_mib,
                FSEVENTSD_GUARD_LOG=str(guard_log),
            )
            result = subprocess.run(["bash", "-c", wrapper], env=env, capture_output=True, text=True, timeout=10)
            kills = kill_log.read_text().splitlines() if kill_log.exists() else []
            pgreps = pgrep_log.read_text().splitlines() if pgrep_log.exists() else []
            logs = guard_log.read_text().splitlines() if guard_log.exists() else []
            return result, kills, logs, pgreps

    def test_healthy_fseventsd_is_left_alone(self):
        result, kills, logs, pgreps = self.run_guard(pid="82596", rss_kib="6880", top_mem="3824K", top_cmprs="0B")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(pgreps, ["-u 0 -x fseventsd"])
        self.assertEqual(kills, [])
        self.assertEqual(logs, [])

    def test_threshold_boundary_511m_vs_512m(self):
        r1, kills1, _, _ = self.run_guard(pid="109", rss_kib="1024", top_mem="511M", top_cmprs="0B")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(kills1, [])
        r2, kills2, _, _ = self.run_guard(pid="109", rss_kib="1024", top_mem="512M", top_cmprs="0B")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(kills2, ["-TERM 109"])

    def test_restarts_when_compressed_memory_leaks_even_with_low_rss(self):
        # Mirrors macrun-unit-06 (#1725) where fseventsd leaked 15G into the compressor.
        result, kills, logs, _ = self.run_guard(pid="109", rss_kib="65536", top_mem="4.6G", top_cmprs="15G+")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(kills, ["-TERM 109"])
        self.assertEqual(len(logs), 1)
        self.assertIn("pid=109", logs[0])
        self.assertIn("cmprs=15G+", logs[0])

    def test_parses_fractional_g_and_t_units(self):
        r1, kills1, _, _ = self.run_guard(pid="109", rss_kib="1024", top_mem="0.5G", top_cmprs="0B")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(kills1, ["-TERM 109"])
        r2, kills2, _, _ = self.run_guard(pid="109", rss_kib="1024", top_mem="0B", top_cmprs="1T")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(kills2, ["-TERM 109"])

    def test_restarts_when_rss_exceeds_threshold_even_when_top_is_empty(self):
        result, kills, logs, _ = self.run_guard(pid="109", rss_kib="600000", top_output="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(kills, ["-TERM 109"])
        self.assertEqual(len(logs), 1)

    def test_handles_non_numeric_and_leading_zero_rss_safely(self):
        r1, kills1, _, _ = self.run_guard(pid="109", rss_kib="-", top_mem="3824K", top_cmprs="0B")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(kills1, [])
        r2, kills2, _, _ = self.run_guard(pid="109", rss_kib="08192", top_mem="3824K", top_cmprs="0B")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(kills2, [])

    def test_rejects_invalid_threshold(self):
        for bad in ("0", "-5", "abc"):
            r, kills, _, _ = self.run_guard(threshold_mib=bad)
            self.assertEqual(r.returncode, 2, bad)
            self.assertEqual(kills, [])

    def test_restarts_when_mem_plus_cmprs_crosses_threshold(self):
        result, kills, logs, _ = self.run_guard(pid="109", rss_kib="300000", top_mem="300M", top_cmprs="250M")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(kills, ["-TERM 109"])
        self.assertEqual(len(logs), 1)

    def test_missing_fseventsd_exits_cleanly(self):
        result, kills, logs, _ = self.run_guard(pid="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(kills, [])
        self.assertEqual(logs, [])


class MacRunHwCheckTests(unittest.TestCase):
    NOW_EPOCH = 1798502400  # 2026-12-29 00:00:00 UTC

    def run_hw_check(self, *, last_out="", log_out="", pmset_out="CPU_Speed_Limit = 100\n",
                     last_rc=0, log_rc=0, pmset_rc=0, panic_files=(), env_extra=None):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp, "bin")
            diag_dir = Path(tmp, "diag")
            bin_dir.mkdir()
            diag_dir.mkdir()
            for fname, age_days in panic_files:
                p = diag_dir / fname
                p.write_text("panic")
                ts = self.NOW_EPOCH - age_days * 86400
                os.utime(p, (ts, ts))

            (bin_dir / "last").write_text(f"#!/usr/bin/env bash\ncat <<'EOF'\n{last_out}\nEOF\nexit {last_rc}\n")
            (bin_dir / "log").write_text(f"#!/usr/bin/env bash\ncat <<'EOF'\n{log_out}\nEOF\nexit {log_rc}\n")
            (bin_dir / "pmset").write_text(f"#!/usr/bin/env bash\ncat <<'EOF'\n{pmset_out}\nEOF\nexit {pmset_rc}\n")
            for name in ("last", "log", "pmset"):
                (bin_dir / name).chmod(0o755)

            env = dict(
                os.environ,
                PATH=f"{bin_dir}:{os.environ['PATH']}",
                MACRUN_HW_DIAG_DIR=str(diag_dir),
                MACRUN_HW_NOW_EPOCH=str(self.NOW_EPOCH),
            )
            if env_extra:
                env.update(env_extra)
            return subprocess.run(["bash", str(HW_CHECK_SCRIPT)], env=env, capture_output=True, text=True)

    def test_healthy_unit_with_recent_clean_reboots_and_long_cold_boot_passes(self):
        # Clean reboots inside 24h/7d (including >15m cold boot and initial wtmp boot) must pass.
        # Normal AppleSPMIPMU sw_reset log line and log show's predicate banner must NOT false-positive.
        last_out = (
            "reboot time                                Mon Dec 28 20:00\n"
            "shutdown time                              Mon Dec 28 19:00\n"
            "reboot time                                Sun Dec 27 12:00\n"
            "shutdown time                              Sun Dec 27 11:59\n"
            "reboot time                                Sat Dec 26 08:00\n"
        )
        log_out = (
            'Filtering the log data using "(process == \\"kernel\\" OR process == \\"DumpPanic\\") '
            'AND (eventMessage CONTAINS \\"vddmain_uvlo\\" OR eventMessage CONTAINS \\"por_warn\\")"\n'
            "Timestamp                       Ty Process[PID:TID]\n"
            "2026-12-28 20:00:05.100 Df kernel[0:1] (AppleSPMIPMU) pmu fault log: sw_reset\n"
        )
        res = self.run_hw_check(last_out=last_out, log_out=log_out)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("abrupt reboots: 0 in 24h", res.stdout)
        self.assertIn("HW_CHECK_OK", res.stdout)

    def test_crash_loop_right_after_clean_shutdown_fails(self):
        # Single clean shutdown at 10:00 must only excuse the 10:01 boot, not crash reboots at 10:05 and 10:10.
        last_out = (
            "reboot time                                Mon Dec 28 10:10\n"
            "reboot time                                Mon Dec 28 10:05\n"
            "reboot time                                Mon Dec 28 10:01\n"
            "shutdown time                              Mon Dec 28 10:00\n"
        )
        res = self.run_hw_check(last_out=last_out)
        self.assertEqual(res.returncode, 1)
        self.assertIn("abrupt reboots: 2 in 24h", res.stdout)
        self.assertIn("repeated abrupt reboots", res.stderr)

    def test_repeated_abrupt_reboots_and_vddmain_uvlo_fail(self):
        # Mirrors macrun-unit-17 (#1768) on 2026-12-28.
        last_out = (
            "reboot time                                Mon Dec 28 13:12\n"
            "reboot time                                Mon Dec 28 12:29\n"
            "reboot time                                Mon Dec 28 12:04\n"
            "reboot time                                Mon Dec 28 08:08\n"
            "reboot time                                Mon Dec 21 21:23\n"
            "shutdown time                              Mon Dec 21 21:23\n"
        )
        log_out = (
            "2026-12-28 13:12:34.273 Df kernel[0:c0a] (AppleSPMIPMU) "
            "pmu fault log: por rst rst_in,reset_in_fall uv,por_warn uv,vddmain_uvlo por rst\n"
        )
        res = self.run_hw_check(last_out=last_out, log_out=log_out)
        self.assertEqual(res.returncode, 1)
        self.assertIn("repeated abrupt reboots", res.stderr)
        self.assertIn("PMU under-voltage", res.stderr)
        self.assertIn("HW_CHECK_FAILED", res.stderr)

    def test_old_year_entries_do_not_wrap_into_current_week(self):
        # Entries from >1 year ago (including Dec 30 2025 when now=2026-12-29 00:00) must never map into the future.
        for last_out in (
            (
                "reboot time                                Thu Dec 10 10:00\n"
                "shutdown time                              Thu Dec 10 09:59\n"
                "reboot time                                Sun Dec 28 13:00\n"
                "reboot time                                Sun Dec 28 12:00\n"
                "reboot time                                Sun Dec 28 11:00\n"
            ),
            (
                "reboot time                                Tue Dec 30 20:00\n"
                "reboot time                                Sun Dec 28 13:00\n"
                "reboot time                                Sun Dec 28 12:00\n"
                "reboot time                                Sun Dec 28 11:00\n"
            ),
        ):
            res = self.run_hw_check(last_out=last_out)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("abrupt reboots: 0 in 24h", res.stdout)

    def test_failed_host_reads_fail_closed(self):
        for kw, msg in (
            ({"last_rc": 1}, "unable to read reboot history"),
            ({"log_rc": 1}, "unable to query unified log"),
            ({"pmset_rc": 1}, "unable to read thermal state"),
        ):
            res = self.run_hw_check(**kw)
            self.assertEqual(res.returncode, 1, kw)
            self.assertIn(msg, res.stderr)

    def test_recent_panic_file_fails_while_old_panic_ignored(self):
        res_old = self.run_hw_check(panic_files=[("kernel-2026-12-01.panic", 14)])
        self.assertEqual(res_old.returncode, 0, res_old.stderr)
        res_new = self.run_hw_check(panic_files=[("panic-full-2026-12-28.ips", 1)])
        self.assertEqual(res_new.returncode, 1)
        self.assertIn("kernel panic reports", res_new.stderr)

    def test_thermal_throttling_fails(self):
        res = self.run_hw_check(pmset_out="Note: No thermal warning level has been recorded\nCPU_Speed_Limit = 60\n")
        self.assertEqual(res.returncode, 1)
        self.assertIn("thermal throttling", res.stderr)

    def test_invalid_env_config_exits_2(self):
        for env_extra in ({"MACRUN_HW_MAX_ABRUPT_24H": "0"}, {"MACRUN_HW_MAX_ABRUPT_7D": "abc"}, {"MACRUN_HW_NOW_EPOCH": "bad"}):
            res = self.run_hw_check(env_extra=env_extra)
            self.assertEqual(res.returncode, 2, env_extra)

    def test_hw_check_mode_and_verify_embedded_payload_match_script(self):
        setup_tests = MacRunSetupTests()
        res, ssh_calls, _ = setup_tests.run_script(["macrun-unit-17", "runner@100.79.165.111", "--hw-check"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(len(ssh_calls), 1)
        self.assertEqual(ssh_calls[0]["stdin"], HW_CHECK_SCRIPT.read_text())

        res_v, ssh_v, _ = setup_tests.run_script(["macrun-unit-17", "runner@100.79.165.111", "--verify"])
        self.assertEqual(res_v.returncode, 0, res_v.stderr)
        self.assertEqual(len(ssh_v), 1)
        m = re.search(r"printf '%s' '([A-Za-z0-9+/=]+)' \| /usr/bin/base64 -D", ssh_v[0]["stdin"])
        self.assertIsNotNone(m)
        self.assertEqual(base64.b64decode(m.group(1)).decode(), HW_CHECK_SCRIPT.read_text())
        self.assertIn('process == "kernel" OR process == "DumpPanic"', HW_CHECK_SCRIPT.read_text())


if __name__ == "__main__":
    unittest.main(buffer=True)
