#!/usr/bin/env python3
"""Offline checks for the shared admin-box script and the host-aware Codex guidance.

Nothing here touches a real host: scripts run in temp directories with fake binaries.
"""
import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ADMIN_TF = (ROOT / "jumpbox2-user-data.tf").read_text()
CODEX_TF = (ROOT / "codex-remote-control.tf").read_text()
JUMPBOX_TF = (ROOT / "jumpbox.tf").read_text()


def between(text, start, end):
    return text.split(start, 1)[1].split(end, 1)[0]


def rendered(template):
    """Approximate Terraform's heredoc rendering for shell checks."""
    template = re.sub(r"(?<!\$)\$\{local\.[a-z0-9_]+\}", ":", template)
    return template.replace("$${", "${").replace("%%{", "%{")


ET_PINS = (("${local.et_release.version}", "9.9.9"), ("${local.et_release.sha256.aarch64}", "PIN_AARCH64"),
           ("${local.et_release.sha256.x86_64}", "PIN_X86_64"))
_ADMIN_TF = ADMIN_TF
for _ref, _value in ET_PINS:
    _ADMIN_TF = _ADMIN_TF.replace(_ref, _value)
ADMIN_SCRIPT = rendered(between(_ADMIN_TF, "jumpbox_2_user_data = <<-SCRIPT\n", "\nSCRIPT\n"))
ET = between(ADMIN_SCRIPT, "# ---------------------------------------------------------------- eternal terminal (pinned 7.x build)\n",
             "# ---------------------------------------------------------------- shell env")
KEY = between(ADMIN_SCRIPT, "# ---------------------------------------------------------------- fcvm-ec2 key\n",
              'echo "admin box ready"')
REFRESH = rendered(between(CODEX_TF, "cat > /usr/local/bin/codex-agents-refresh <<'GENAGENTS'\n", "\nGENAGENTS\n"))
FCVM_KEY_MARKER = "FAKEFCVMKEYMATERIAL0123456789"
FAKE_FCVM_KEY = f"-----BEGIN OPENSSH PRIVATE KEY-----\n{FCVM_KEY_MARKER}\n-----END OPENSSH PRIVATE KEY-----"


def executable(path, body):
    with open(path, "w") as fh:
        fh.write(body)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)


class AdminBoxScriptTests(unittest.TestCase):
    def test_whole_script_is_shell_syntax_valid(self):
        subprocess.run(["bash", "-n"], input=ADMIN_SCRIPT, text=True, check=True)

    def select_et(self, usr_bin=None, usr_local=None):
        tmp = tempfile.mkdtemp()
        paths = []
        for name, body in (("usr-bin-etserver", usr_bin), ("usr-local-etserver", usr_local)):
            path = os.path.join(tmp, name)
            if body is not None:
                executable(path, body)
            paths.append(path)
        loop = 'ET_BIN=""\n' + between(ET, 'ET_BIN=""\n', "\ndone\n") + "\ndone\n"
        loop = loop.replace("/usr/bin/etserver /usr/local/bin/etserver", " ".join(paths))
        out = subprocess.run(["bash"], input=loop + 'printf "%s" "$ET_BIN"', text=True,
                             capture_output=True, check=True).stdout
        return os.path.basename(out) if out else ""

    def test_a_working_etserver_is_found_when_none_is_pinned_for_the_arch(self):
        version_6 = '#!/bin/sh\necho "et version 6.2.11"\nexit 1\n'
        self.assertEqual(self.select_et(usr_local=version_6), "usr-local-etserver")
        self.assertEqual(self.select_et(usr_bin="#!/bin/sh\nexit 1\n", usr_local=version_6), "usr-local-etserver")
        self.assertEqual(self.select_et(usr_bin='#!/bin/sh\necho "et version 7.0.1"\n', usr_local=version_6),
                         "usr-bin-etserver")
        self.assertEqual(self.select_et(), "")

    def run_et(self, usr_bin=None, usr_local=None, good_checksum=True):
        """Run the whole Eternal Terminal block with fake curl, apt-get, uname and systemctl in a temp root."""
        tmp = Path(tempfile.mkdtemp())
        stubs, root, dist = tmp / "stubs", tmp / "root", tmp / "dist"
        for d in (stubs, root / "usr/bin", root / "usr/local/bin", root / "etc/systemd/system", dist):
            d.mkdir(parents=True)
        for name in ("et", "etserver", "etterminal"):
            executable(dist / name, '#!/bin/sh\necho "et version 9.9.9"\n')
        subprocess.run(["tar", "czf", str(tmp / "et.tgz"), "-C", str(dist), "et", "etserver", "etterminal"], check=True)
        digest = subprocess.run(["sha256sum", str(tmp / "et.tgz")], capture_output=True, text=True,
                                check=True).stdout.split()[0]
        if usr_bin is not None:
            executable(root / "usr/bin/etserver", usr_bin)
        if usr_local is not None:
            for name in ("et", "etserver", "etterminal"):
                executable(root / "usr/local/bin" / name, usr_local)
        executable(stubs / "uname", "#!/bin/sh\necho aarch64\n")
        executable(stubs / "apt-get", "#!/bin/sh\nexit 0\n")
        executable(stubs / "curl", f'#!/bin/bash\necho "$*" >> {tmp}/curl.log\n'
                   f'while [ $# -gt 0 ]; do [ "$1" = -o ] && cp {tmp}/et.tgz "$2"; shift; done\n')
        executable(stubs / "systemctl", f'#!/bin/sh\necho "$*" >> {tmp}/systemctl.log\n')
        block = ET.replace("PIN_AARCH64", digest if good_checksum else "0" * 64)
        for path in ("/usr/local/lib/et-previous", "/usr/local/bin/", "/usr/bin/", "/etc/systemd/system/"):
            block = block.replace(path, f"{root}{path}")
        r = subprocess.run(["bash", "-c", block], env={"PATH": f"{stubs}:/usr/bin:/bin"}, capture_output=True,
                           text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        read = lambda p: p.read_text() if p.exists() else ""
        return root, read(tmp / "systemctl.log"), read(tmp / "curl.log"), r.stdout

    def test_another_version_is_replaced_by_the_pinned_build_and_restarted_once(self):
        root, systemctl, curl, _ = self.run_et(usr_local='#!/bin/sh\necho "et version 6.2.11"\nexit 1\n')
        self.assertIn("binaries-7.x/et-aarch64.tar.gz", curl)
        self.assertIn("9.9.9", (root / "usr/bin/etserver").read_text())
        self.assertFalse((root / "usr/local/bin/etserver").exists())
        self.assertFalse((root / "usr/local/bin/etterminal").exists())
        self.assertTrue((root / "usr/local/lib/et-previous/etserver").exists())
        self.assertIn(f"ExecStart={root}/usr/bin/etserver --port 2022",
                      (root / "etc/systemd/system/etserver.service").read_text())
        self.assertEqual(systemctl.count("restart etserver.service"), 1)

    def test_the_pinned_version_is_left_alone(self):
        root, systemctl, curl, _ = self.run_et(usr_bin='#!/bin/sh\necho "et version 9.9.9"\n')
        self.assertEqual(curl, "")
        self.assertNotIn("restart", systemctl)
        self.assertIn("enable --now etserver.service", systemctl)

    def test_a_bad_checksum_keeps_the_current_build_and_never_restarts(self):
        old = '#!/bin/sh\necho "et version 6.2.11"\n'
        root, systemctl, _, out = self.run_et(usr_local=old, good_checksum=False)
        self.assertIn("6.2.11", (root / "usr/local/bin/etserver").read_text())
        self.assertFalse((root / "usr/bin/etserver").exists())
        self.assertNotIn("restart", systemctl)
        self.assertIn("not installed", out)

    def test_fcvm_key_is_never_overwritten_and_never_traced(self):
        self.assertIn('if [ -s "$FCVM_KEY_FILE" ]; then', KEY)
        fetch = KEY.index("secretsmanager get-secret-value")
        self.assertLess(KEY.index("set +x"), fetch)
        self.assertIn("unset FCVM_KEY", KEY[fetch:])
        self.assertIn("set -x", KEY[fetch:])

    def run_key_block(self, prelude, key_present=False, block=None):
        """Run the real fcvm-ec2 key block with a fake aws and a temp home directory."""
        tmp = tempfile.mkdtemp()
        home, stubs = os.path.join(tmp, "home"), os.path.join(tmp, "stubs")
        os.makedirs(os.path.join(home, ".ssh"))
        os.makedirs(stubs)
        executable(os.path.join(stubs, "aws"), '#!/bin/sh\ntouch "$FAKE_AWS_CALLED"\nprintf \'%s\\n\' "$FAKE_KEY"\n')
        executable(os.path.join(stubs, "install"), '#!/bin/bash\nmkdir -p "${@: -1}"\n')
        executable(os.path.join(stubs, "chown"), "#!/bin/sh\nexit 0\n")
        key_file = Path(home, ".ssh", "fcvm-ec2")
        if key_present:
            key_file.write_text("existing key\n")
        script = f"{prelude}\n{(block or KEY).replace('/home/ubuntu', home)}\necho after-fcvm-key-block\n"
        env = dict(os.environ, PATH=f"{stubs}:{os.environ['PATH']}", FAKE_KEY=FAKE_FCVM_KEY,
                   FAKE_AWS_CALLED=os.path.join(tmp, "aws-called"))
        proc = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
        return proc, key_file, Path(tmp, "aws-called")

    def test_fcvm_key_stays_out_of_the_trace_and_the_callers_tracing_returns(self):
        proc, key_file, _ = self.run_key_block("set -uxo pipefail")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn(FCVM_KEY_MARKER, proc.stdout + proc.stderr)
        self.assertIn(FCVM_KEY_MARKER, key_file.read_text())
        self.assertIn("+ echo after-fcvm-key-block", proc.stderr)

    def test_fcvm_key_block_leaves_an_untraced_caller_untraced(self):
        proc, key_file, _ = self.run_key_block("set -uo pipefail")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse([line for line in proc.stderr.splitlines() if line.startswith("+")], proc.stderr)
        self.assertIn(FCVM_KEY_MARKER, key_file.read_text())

    def test_an_existing_fcvm_key_is_kept_without_reading_the_secret(self):
        proc, key_file, aws_called = self.run_key_block("set -uxo pipefail", key_present=True)
        self.assertIn("fcvm-ec2 key already present", proc.stdout)
        self.assertEqual(key_file.read_text(), "existing key\n")
        self.assertFalse(aws_called.exists())

    def test_the_fcvm_key_harness_catches_a_leak(self):
        self.assertIn("\n  set +x\n", KEY)
        proc, _, _ = self.run_key_block("set -uxo pipefail", block=KEY.replace("\n  set +x\n", "\n", 1))
        self.assertIn(FCVM_KEY_MARKER, proc.stderr)

    def test_admin_role_is_set_right_before_the_codex_block(self):
        self.assertRegex(ADMIN_TF, r"FLEET_HOST_ROLE=admin\n\$\{local\.codex_remote_control\}")

    def test_original_jumpbox_fetches_the_shared_script_without_replacement(self):
        instance = between(JUMPBOX_TF, 'resource "aws_instance" "jumpbox" {', "\n}\n")
        self.assertIn("s3://ejc3-dev-scripts/user-data/jumpbox.sh", instance)
        self.assertRegex(instance, r"(?s)ignore_changes\s*=\s*\[.*?user_data,")
        self.assertIn("depends_on = [aws_s3_object.jumpbox_user_data]", instance)
        self.assertRegex(ADMIN_TF, r'(?s)resource "aws_s3_object" "jumpbox_user_data".*?key\s*=\s*"user-data/jumpbox.sh"'
                                   r'.*?content\s*=\s*local\.jumpbox_2_user_data')


class CodexGuidanceTests(unittest.TestCase):
    def render(self, role, devhop=None):
        tmp = tempfile.mkdtemp()
        home = os.path.join(tmp, "home")
        os.makedirs(os.path.join(home, ".ssh"))
        role_file = os.path.join(tmp, "fleet-host-role")
        if role is not None:
            with open(role_file, "w") as fh:
                fh.write(role + "\n")
        if devhop is not None:
            with open(os.path.join(home, ".ssh", "config.d-devhop"), "w") as fh:
                fh.write(devhop)
        script = (REFRESH.replace("/etc/fleet-host-role", role_file)
                  .replace("/home/ubuntu", home)
                  .replace("install -d -o ubuntu -g ubuntu -m 755", "install -d -m 755")
                  .replace("install -m 644 -o ubuntu -g ubuntu", "install -m 644"))
        subprocess.run(["bash"], input=script, text=True, capture_output=True, check=True)
        return Path(home, "Documents", "Codex", "AGENTS.md").read_text()

    def test_refresh_script_is_shell_syntax_valid(self):
        subprocess.run(["bash", "-n"], input=REFRESH, text=True, check=True)

    def test_admin_boxes_are_told_they_are_not_a_sandbox(self):
        text = self.render("admin")
        for expected in ("AWS AdministratorAccess", "not a sandbox", "fresh git",
                         "Ask before restarting", "connect back to a jumpbox"):
            self.assertIn(expected, text)
        # "jumpbox" contains "pbox", so look for the stale key's file name and phrasing instead.
        for forbidden in ("passwordless sudo", "isolation boundary", "spot instance", "pbox-key", "`pbox`"):
            self.assertNotIn(forbidden, text)

    def test_metal_boxes_list_their_real_hop_aliases(self):
        devhop = ("Host fcvm-arm fcvm-metal-arm\n    HostName 1.2.3.4\n    User ubuntu\n\n"
                  "Host dolphin dolphin-labs\n    HostName 5.6.7.8\n    User ejc3\n")
        text = self.render("metal", devhop)
        for expected in ("passwordless sudo", "ssh fcvm-arm\n", "ssh dolphin\n", "no key to any jumpbox"):
            self.assertIn(expected, text)
        for forbidden in ("AdministratorAccess", "pbox-key", "`pbox`"):
            self.assertNotIn(forbidden, text)

    def test_a_missing_role_file_defaults_to_metal(self):
        self.assertIn("passwordless sudo", self.render(None, ""))

    def test_the_setup_records_the_role_with_metal_as_default(self):
        self.assertIn("""printf '%s\\n' "$${FLEET_HOST_ROLE:-metal}" > /etc/fleet-host-role""", CODEX_TF)


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
