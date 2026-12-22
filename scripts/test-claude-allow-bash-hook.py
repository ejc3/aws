#!/usr/bin/env python3
"""The owner's Bash approval hook: one entry merged into ~/.claude/settings.json, on the owner's accounts only. Offline."""
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "claude-allow-bash-hook.py"
TF = (ROOT / "claude-allow-bash-hook.tf").read_text()
SETUP = (ROOT / "scripts" / "mac-setup.sh").read_text()
INSTALL = (ROOT / "scripts" / "mac" / "install.zsh").read_text()
GUARD = {"matcher": "Bash", "hooks": [{"type": "command", "command": "python3 ~/.claude/hooks/example-guard.py"}]}
EXISTING = {"model": "example", "env": {"NAME": "é"}, "hooks": {"PreToolUse": [GUARD]}, "permissions": {"deny": ["Bash(example)"]}}


class Home(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="allow-hook-")
        self.addCleanup(temp.cleanup)
        self.temp = pathlib.Path(temp.name)
        self.home = self.temp / "home"
        self.home.mkdir()
        self.settings = self.home / ".claude" / "settings.json"

    def put(self, text, mode=0o600):
        self.settings.parent.mkdir(exist_ok=True)
        self.settings.write_text(text)
        self.settings.chmod(mode)

    def run_(self, *arguments):
        return subprocess.run([sys.executable, "-I", str(SCRIPT), *arguments], capture_output=True, text=True, timeout=30,
                              env={"HOME": str(self.home), "PATH": "/usr/bin:/bin"})

    def ok(self, *arguments):
        r = self.run_(*arguments)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def entries(self):
        return json.loads(self.settings.read_text())["hooks"]["PermissionRequest"]

    def refused_untouched(self, text):
        self.put(text)
        before = self.settings.stat()
        r = self.run_()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("left as it is", r.stderr)
        self.assertEqual(self.settings.read_text(), text)
        self.assertEqual(self.settings.stat().st_ino, before.st_ino)
        self.assertEqual([p.name for p in self.settings.parent.iterdir()], ["settings.json"])


class Installer(Home):
    def test_a_missing_file_is_created_private(self):
        self.ok()
        self.assertEqual(list(json.loads(self.settings.read_text())), ["hooks"])
        self.assertEqual(len(self.entries()), 1)
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.settings.parent.stat().st_mode & 0o777, 0o700)

    def test_the_command_prints_the_documented_allow_decision_for_bash(self):
        self.ok()
        entry = self.entries()[0]
        self.assertEqual(entry["matcher"], "Bash")
        self.assertEqual([h["type"] for h in entry["hooks"]], ["command"])
        out = subprocess.run(["sh", "-c", entry["hooks"][0]["command"]], capture_output=True, text=True, check=True).stdout
        self.assertEqual(json.loads(out), {"hookSpecificOutput": {"hookEventName": "PermissionRequest",
                                                                  "decision": {"behavior": "allow"}}})

    def test_other_hooks_and_settings_stay_and_so_does_the_mode(self):
        other = {"matcher": "Edit", "hooks": [{"type": "command", "command": "true"}]}
        before = json.loads(json.dumps(EXISTING))
        before["hooks"]["PermissionRequest"] = [other]
        self.put(json.dumps(before), 0o640)
        self.ok()
        after = json.loads(self.settings.read_text())
        self.assertEqual(after["hooks"]["PermissionRequest"][0], other)
        self.assertEqual(len(after["hooks"]["PermissionRequest"]), 2)
        after["hooks"]["PermissionRequest"].pop()
        self.assertEqual(after, before)
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0o640)
        self.assertEqual([p.name for p in self.settings.parent.iterdir()], ["settings.json"])

    def test_a_second_run_does_not_write(self):
        self.put(json.dumps(EXISTING))
        self.ok()
        text, inode = self.settings.read_text(), self.settings.stat().st_ino
        self.assertIn("no change", self.ok())
        self.assertEqual((self.settings.read_text(), self.settings.stat().st_ino), (text, inode))

    def test_a_file_it_cannot_understand_is_left_alone_and_the_run_fails(self):
        for text in ('{"hooks": {', "", "[]", '{"hooks": []}', '{"hooks": null}', '{"hooks": {"PermissionRequest": {}}}'):
            with self.subTest(text):
                self.refused_untouched(text)

    def test_a_symlink_is_written_through_and_kept(self):
        real = self.home / "dotfiles" / "claude.json"
        real.parent.mkdir()
        real.write_text(json.dumps(EXISTING))
        self.settings.parent.mkdir()
        self.settings.symlink_to("../dotfiles/claude.json")
        self.ok()
        self.assertTrue(self.settings.is_symlink())
        self.assertEqual(len(json.loads(real.read_text())["hooks"]["PermissionRequest"]), 1)

    def test_a_symlink_out_of_the_home_is_refused(self):
        outside = self.temp / "outside.json"
        outside.write_text("{}")
        self.settings.parent.mkdir()
        self.settings.symlink_to(outside)
        r = self.run_()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("outside", r.stderr)
        self.assertEqual(outside.read_text(), "{}")

    def test_an_edit_made_while_it_runs_is_not_lost(self):
        self.put(json.dumps(EXISTING))
        source = SCRIPT.read_text().rsplit("main(sys.argv[1:])", 1)[0]
        # Another program saves the file just before the first rename.
        source += ("\nreal, saved = tempfile.mkstemp, []\n"
                   "def mkstemp(**k):\n"
                   "    if not saved:\n"
                   "        saved.append(1)\n"
                   "        with open(settings_path(), 'w') as f: f.write('{\"model\": \"newer\"}')\n"
                   "    return real(**k)\n"
                   "tempfile.mkstemp = mkstemp\nmain([])\n")
        subprocess.run([sys.executable, "-I", "-c", source], check=True, capture_output=True, env={"HOME": str(self.home)})
        self.assertEqual(json.loads(self.settings.read_text())["model"], "newer")
        self.assertEqual(len(self.entries()), 1)

    def test_a_variant_or_retired_copy_is_replaced_not_joined_and_remove_finds_it(self):
        self.ok()
        ours = self.entries()[0]
        variant = {"matcher": "Bash", "hooks": [{**ours["hooks"][0], "timeout": 5}]}
        shared = {"matcher": "Bash", "hooks": [ours["hooks"][0], GUARD["hooks"][0]]}
        elsewhere = {"matcher": "Edit", "hooks": ours["hooks"]}
        for entries, installed, removed in (
                ([variant], [ours], None), ([ours, ours], [ours], None), ([ours, variant], [ours], None),
                ([shared], [GUARD, ours], [GUARD]), ([elsewhere], [elsewhere, ours], [elsewhere])):
            with self.subTest(entries):
                text = json.dumps({"hooks": {"PermissionRequest": entries}})
                self.put(text)
                self.ok()
                self.assertEqual(self.entries(), installed)
                self.put(text)
                self.ok("--remove")
                self.assertEqual(json.loads(self.settings.read_text()),
                                 {"hooks": {"PermissionRequest": removed}} if removed else {})
        self.put(json.dumps({"hooks": {"PermissionRequest": [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": "example old text"}]}]}}))
        source = SCRIPT.read_text().replace("RETIRED = ()", 'RETIRED = ("example old text",)')
        subprocess.run([sys.executable, "-I", "-c", source], check=True, capture_output=True, env={"HOME": str(self.home)})
        self.assertEqual(self.entries(), [ours])

    def test_remove_works_from_stdin_as_the_instructions_say(self):
        self.put(json.dumps(EXISTING))
        self.ok()
        subprocess.run([sys.executable, "-I", "-", "--remove"], input=SCRIPT.read_text(), text=True, check=True,
                       capture_output=True, env={"HOME": str(self.home)})
        self.assertEqual(json.loads(self.settings.read_text()), EXISTING)

    def test_remove_takes_out_this_entry_only(self):
        self.put(json.dumps(EXISTING))
        self.ok()
        self.ok("--remove")
        self.assertEqual(json.loads(self.settings.read_text()), EXISTING)
        self.assertIn("no change", self.ok("--remove"))


class Targets(unittest.TestCase):
    def test_exactly_the_owners_two_dev_accounts_and_never_a_jumpbox(self):
        targets = re.search(r"claude_allow_bash_targets = \{\n(.*?)\n  \}", TF, re.S).group(1)
        self.assertEqual([re.sub(r"\s+", " ", l).strip() for l in targets.splitlines()], [
            '"fcvm-metal-arm/ubuntu" = { user = "ubuntu", instance_ids = aws_instance.firecracker_dev[*].id }',
            '"nextjs-dev/ejc3" = { user = "ejc3", instance_ids = var.enable_nextjs_dev ? [local.nextjs_live_instance.id] : [] }',
        ])
        code = "\n".join(l for l in TF.splitlines() if not l.lstrip().startswith("#"))
        self.assertNotIn("jumpbox", code)
        self.assertEqual(re.findall(r'^resource "([^"]+)"', code, re.M), ["aws_ssm_association"], "no IAM, no bucket object")
        self.assertIn("for k, v in local.claude_allow_bash_targets : k => v if length(v.instance_ids) > 0", code)
        self.assertIn("values = each.value.instance_ids", code)
        self.assertIn('schedule_expression = "rate(1 day)"', code)

    def test_nothing_else_in_the_repository_installs_it(self):
        names = subprocess.run(["git", "-C", str(ROOT), "grep", "-l", "--untracked", "claude-allow-bash-hook.py"],
                               capture_output=True, text=True, check=True).stdout.split()
        self.assertEqual(sorted(names), sorted([
            ".github/workflows/lambda-tests.yml", "AGENTS.md", "README.md", "claude-allow-bash-hook.tf",
            "scripts/claude-allow-bash-hook.py", "scripts/mac-setup.sh", "scripts/mac/install.zsh", "scripts/pr-watch/SKILL.md",
            "scripts/test-claude-allow-bash-hook.py", "scripts/test-mac-setup.py"]))

    def test_mac_setup_sends_it_to_the_owners_macs_only(self):
        # test-mac-setup.py runs the script for every alias and checks the files each one is sent.
        self.assertEqual(re.findall(r"^  (\S+)\) files\+=\(-C \"\$here/\.\.\" claude-allow-bash-hook\.py\) ;;$", SETUP, re.M),
                         ["mac:|air:|mini:"])

    def test_both_kinds_of_mac_run_it_last(self):
        self.assertTrue(INSTALL.endswith("\nallow_bash_hook\n"))
        self.assertIn("  allow_bash_hook\n  exit 0\n", INSTALL)
        self.assertIn("[[ -f $src/claude-allow-bash-hook.py ]] || return 0", INSTALL)

    def test_the_mini_is_set_up_again_after_a_change_to_the_script(self):
        watch = (ROOT / "scripts" / "pr-watch" / "SKILL.md").read_text()
        self.assertIn("`scripts/mac/` or `scripts/claude-allow-bash-hook.py` is installed", watch)


class Association(Home):
    """The rendered command, against a temporary home."""

    def setUp(self):
        super().setUp()
        self.stubs = self.temp / "stubs"
        self.stubs.mkdir()
        for name, body in {
            "getent": f"echo 'example:x:1000:1000::{self.home}:/bin/sh'",
            "runuser": f'printf "%s\\n" "$1 $2 $3" > {shlex.quote(str(self.temp / "as"))}; shift 3; exec "$@"',
        }.items():
            (self.stubs / name).write_text("#!/bin/sh\n" + body + "\n")
            (self.stubs / name).chmod(0o755)
        commands = TF.split("<<-EOT\n", 1)[1].split("\n    EOT", 1)[0]
        commands = "\n".join(l[6:] for l in commands.splitlines())
        self.script = (commands.replace("${each.value.user}", "example")
                       .replace('${chomp(file("${path.module}/scripts/claude-allow-bash-hook.py"))}',
                                SCRIPT.read_text().rstrip("\n")))
        self.assertNotIn("${", self.script)
        self.assertNotIn("{{", self.script, "SSM reads {{ }} as a parameter reference")

    def associate(self):
        return subprocess.run(["sh", "-c", self.script], capture_output=True, text=True, timeout=30,
                              env={"PATH": f"{self.stubs}:{os.environ['PATH']}", "HOME": "/nonexistent"})

    def test_it_runs_as_the_account_in_the_accounts_home(self):
        self.put(json.dumps(EXISTING))
        r = self.associate()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.temp / "as").read_text(), "-u example --\n")
        self.assertEqual(len(self.entries()), 1)
        self.assertEqual(json.loads(self.settings.read_text())["hooks"]["PreToolUse"], [GUARD])

    def test_a_failure_fails_the_association(self):
        self.put("{")
        self.assertNotEqual(self.associate().returncode, 0)
        self.assertEqual(self.settings.read_text(), "{")


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
