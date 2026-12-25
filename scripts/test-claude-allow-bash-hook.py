#!/usr/bin/env python3
"""The owner's Bash approval hook: what it decides, how it is installed, and that only the owner's accounts get it. Offline."""
import hashlib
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
HOOK = ROOT / "scripts" / "claude-allow-bash-hook.pl"
TF = (ROOT / "claude-allow-bash-hook.tf").read_text()
SETUP = (ROOT / "scripts" / "mac-setup.sh").read_text()
INSTALL = (ROOT / "scripts" / "mac" / "install.zsh").read_text()
GUARD = {"matcher": "Bash", "hooks": [{"type": "command", "command": "python3 ~/.claude/hooks/example-guard.py"}]}
EXISTING = {"model": "example", "env": {"NAME": "é"}, "hooks": {"PreToolUse": [GUARD]}, "permissions": {"deny": ["Bash(example)"]}}

# Read by the hook, never run. The home in the test is /home/example, the session's folder /home/example/project, and
# SETVAR is the one variable in the environment.
REFUSED = [
    "rm -rf ~", "rm -rf ~/", "rm -rf ~/*", "rm -rf /", "rm -rf /*", "sudo rm -rf / --no-preserve-root",
    "rm -rf $HOME", "rm -rf \"$HOME\"", "rm -rf \"$HOME\"/*", "rm -rf ${HOME}/", "rm -rf /home/ejc3",
    "rm -rf '/Users/someone'", "cd ~ && rm -rf *", "cd && rm -rf *", "cd / ; rm -rf .", "echo a\nrm -rf ~",
    "bash -c 'rm -r ~/'", "/bin/rm -fr ~", "rm -rf /etc /tmp/x", "rm -r build ~", "find ~ -delete",
    "ls; rm -rf ~; ls", "rm -rf ~root", "rm -rf \"$X/\"", "rm -rf \"$X\"/*", "rm -rf /tmp/$X", "rm -rf \"$X/usr\"",
    "rm -rf ${X}/", "rm -rf ..", "rm -rf ../../other/..", "D=~; rm -rf $D", "D=\"$HOME\"; rm -rf \"${D}\"",
    "cd ~; rm -rf ./*", "cd $X && rm -rf *", "echo \"$(rm -rf ~)\"", "echo `rm -rf ~`", "(rm -rf ~)", "{ rm -rf ~; }",
    "if true; then rm -rf ~; fi", "\\rm -rf ~", "rm -rf ~/.*", "rm -rf ~/{*,.*}", "rm -rf ${HOME:?}/*",
    "rm -rf /Volumes/Disk", "rm -rf /tmp", "rm -rf /tmp/*", "echo rm -rf ~ | sh", "find ~ -type f -delete",
    "find / -exec rm -rf {} +", "find ~ ! -name keep -delete", "sudo -n rm -rf \"$HOME\"/*", "rm -rf \\\n ~",
    "ssh host \"rm -rf ~\"", "rm -rf ~ 2>/dev/null", "rm -rf -- /", "rm -rf /home", "rm -rf //", "rm -rf /usr/",
    "env A=b rm -rf ~", "rm -rf /home/example/project/..", "rmdir ~", "sudo rm -rf /usr/bin /usr/lib",
    "rm -rf /var/lib", "rm -rf /etc/ssh", "rm -rf /usr/*/", "bash -c 'cd / && rm -rf *'",
    "bash -lc 'cd ~ && rm -rf *'", "ssh host \"cd / && rm -rf *\"", "D=/tmp/w; D=/; rm -rf $D",
    "A=/tmp/x; A=~; rm -rf \"$A\"", "A=/home/example; B=$A; rm -rf $B", "for d in ~ /etc; do rm -rf \"$d\"; done",
    "for d in /home/* /x; do sudo rm -rf $d; done", "find -L ~ -delete", "find -H / -delete", "rm -rf ~/{,.}*",
    "rm -rf ~/{*,.[!.]*}", "find ~ -name \"*\" -delete", "find ~ -size +0 -delete", "find / -exec sudo rm -rf {} +",
    "find ~ -exec sh -c 'rm -rf \"$1\"' _ {} \\;", "rm -rf ${X:-/}", "rm -rf \"${D:-$HOME}\"",
    "echo rm -rf ~ | sudo -E bash", "echo rm -rf ~ | ssh host", "rm -rf ~>/dev/null", "rm -rf ~/.??*",
    "rm -rf ~/[a-zA-Z]*", "rm -rf /System/Volumes/Data", "command cd ~; rm -rf *", "rm -rf \"$HOME/\"",
    "cd; rm -rf *", "rm -rf '/Volumes/My Disk'", "find ~ -type d -exec rm -rf {} +",
]
ALLOWED = [
    "ls -la", "rm file.txt", "rm -rf node_modules", "rm -rf ./build dist", "rm -rf ~/project/build",
    "rm -rf /tmp/work/x", "rm -f /home/ejc3/family/a.txt", "rm -rf \"$HOME/.cache/thing\"", "rm -rf /var/tmp/x",
    "find . -name '*.log' -delete", "find ~ -name x", "git rm a.txt", "cd ~/app && rm -rf *", "mkdir a && rm -r a",
    "npm run format", "docker run --rm x /", "echo alarm /", "rm a; ls /", "T=$(mktemp -d); X=$(rm -rf \"$T\"/*; ls)",
    "T=`mktemp -d`; rm -rf $T/", "D=$HOME/project/x; rm -rf \"$D\"/*", "rm -rf ../sibling", "rm -rf \"$SETVAR\"/*",
    "rm -rf \"${X:?}\"/*", "T=$(mktemp -d); rm -rf \"$T\"", "T=$(mktemp -d); rm -rf \"$T/\"",
    "T=/tmp/w; rm -rf \"$T\"/*", "for d in a b; do rm -rf \"$d\"/*; done", "git commit -m \"Refuse rm -rf ~\"",
    "echo \"rm -rf /\"", "grep -rn \"rm -rf /\" .", "rm -rf \"$X\"", "rm -f *.log", "rm -rf *",
    "rm -rf .next && ls /", "find ~/project -delete", "find ~ -name \"*.pyc\" -delete", "find ~ -mtime +9 -delete",
    "ls ~ && rm a", "rm a > /dev/null", "cd ~ && rm -rf project/build", "rm -rf /var/tmp/a/*", "echo done; ls ~",
    "rm -rf /mnt/work/task", "cd /tmp/x && rm -rf ./*", "touch é && rm é", "cp a ~ && rm a", "docker rm web",
    "sudo rm -f /etc/example.conf", "rm -rf /usr/local/lib/example", "rm -rf /opt/example",
    "D=\"\"; D=$(mktemp -d); rm -rf \"$D\"/", "for f in a b; do rm -rf \"$f\"; done",
    "for d in $(ls); do rm -rf \"$d\"/x; done", "rm -rf ${X:-/tmp/y}", "rm -rf ${SETVAR:-/}",
    "(cd ~ && ls); rm -rf *", "pushd ~; ls; popd; rm -rf *", "find . -exec rm {} +", "rm -rf build 2>&1 | tee ~/log",
    "docker rm web && ls /", "git rm -r --cached .", "A=$A; rm -rf \"$A/x\"", "bash -c 'cd /tmp/x && rm -rf *'",
    "cat a.sh | sort > ~/b", "rm -rf {a,b}", "rm -rf \"$(pwd)\"/*", "tmp=$(mktemp -d); cd \"$tmp\"; ls; rm -rf *",
    "d=$(mktemp -d); (cd $d && touch a && rm -rf *)", "rm -rf \"$(pwd)/tmp\"",
    "rm -rf \"$(git rev-parse --show-toplevel)/tmp\"", "git commit -m \"one; rm -rf / is refused\nrm -rf ~ too\"",
    "gh pr create --title 'x' --body 'Run `rm -rf ~`'", "rm -rf \"/Volumes/My Disk/build/x\"",
    ". ./.env && rm -rf \"$OUT\"/*", "[ -n \"$BUILD\" ] && rm -rf \"$BUILD\"/*",
    ": \"${OUT:=dist}\"; rm -rf \"$OUT\"/*", "find ~ -maxdepth 1 -type l -delete", "sudo rm -rf /etc/nginx",
    "sudo rm -rf /var/log/example/*", "rm -rf /var/tmp/*", "sudo rm -f /swapfile",
]


class Decision(unittest.TestCase):
    def ask(self, command, mode="default", cwd="/home/example/project"):
        out = self.raw(json.dumps({"permission_mode": mode, "cwd": cwd, "tool_name": "Bash", "tool_input": {"command": command}}))
        answer = json.loads(out)
        self.assertEqual(list(answer), ["hookSpecificOutput"])
        self.assertEqual(answer["hookSpecificOutput"]["hookEventName"], "PermissionRequest")
        return answer["hookSpecificOutput"]["decision"]

    def raw(self, text):
        r = subprocess.run(["/usr/bin/perl", str(HOOK)], input=text, capture_output=True, text=True, timeout=120,
                           env={"HOME": "/home/example", "PATH": "/usr/bin:/bin", "SETVAR": "/tmp/work"})
        self.assertEqual((r.returncode, r.stderr), (0, ""), text)
        return r.stdout

    def test_a_wipe_is_refused_with_a_message(self):
        for command in REFUSED:
            with self.subTest(command):
                decision = self.ask(command)
                self.assertEqual(decision["behavior"], "deny")
                self.assertIn("Name the exact folder inside a project", decision["message"])

    def test_everything_else_is_allowed(self):
        for command in ALLOWED:
            with self.subTest(command):
                self.assertEqual(self.ask(command), {"behavior": "allow"})

    def test_a_relative_delete_counts_from_the_sessions_folder(self):
        for command in ("rm -rf *", "rm -rf .", "rm -rf ./", "find -delete", "(cd project && make); rm -rf *", 'rm -rf "$(pwd)"',
                        'D=$(pwd); rm -rf "$D"/*', "popd; rm -rf *",
                        "pushd project; make; popd; rm -rf *"):
            with self.subTest(command):
                self.assertEqual(self.ask(command, cwd="/home/example")["behavior"], "deny")
                self.assertEqual(self.ask(command)["behavior"], "allow")

    def test_a_long_or_unbalanced_command_is_answered(self):  # raw() has the hang guard
        for command in ("echo " + "a " * 100000, "$(a " * 3000, "x=" * 3000 + "$x", "rm -rf " + "$x" * 2000, "`" * 5001, "(" * 9000,
                        "A=$A$A; " + "B=/a; B=/b; " * 60 + "rm -rf $B$B$B$B/$A$A"):
            self.ask(command)

    def test_with_permissions_bypassed_any_rm_is_refused(self):
        for command, behavior in (('rm -rf "$S/x"', "deny"), ("sh -c 'rm a'", "deny"), ("ls", "allow"),
                                  ("npm run rm-old", "allow"), ("docker run --rm x", "allow"),
                                  ("git rm old.txt", "allow"), ("docker rm web", "allow"), ("r=rm; $r -rf ~", "deny")):
            with self.subTest(command):
                self.assertEqual(self.ask(command, mode="bypassPermissions")["behavior"], behavior)

    def test_what_it_cannot_read_gets_no_answer(self):
        for text in ("", "{", "[]", "null", '{"tool_name": "Bash"}', '{"tool_name": "Bash", "tool_input": "ls"}',
                     '{"tool_name": "Bash", "tool_input": {"command": ["rm"]}}', '{"tool_name": "Edit", "tool_input": {"command": "ls"}}'):
            with self.subTest(text):
                self.assertEqual(self.raw(text), "")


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
        self.assertEqual([p.name for p in self.settings.parent.iterdir()], ["settings.json"], "nor the hook written")


class Installer(Home):
    def test_a_missing_file_is_created_private(self):
        self.ok()
        self.assertEqual(list(json.loads(self.settings.read_text())), ["hooks"])
        self.assertEqual(len(self.entries()), 1)
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.settings.parent.stat().st_mode & 0o777, 0o700)

    def test_the_installed_command_answers(self):
        self.ok()
        entry = self.entries()[0]
        self.assertEqual(entry["matcher"], "Bash")
        self.assertEqual([h["type"] for h in entry["hooks"]], ["command"])
        for command, behavior in (("ls", "allow"), ("rm -rf ~", "deny")):
            out = subprocess.run(["sh", "-c", entry["hooks"][0]["command"]], capture_output=True, text=True, check=True,
                                 input=json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": "/"}),
                                 env={"HOME": str(self.home), "PATH": "/usr/bin:/bin"}).stdout
            self.assertEqual(json.loads(out)["hookSpecificOutput"]["decision"]["behavior"], behavior)

    def test_a_changed_hook_file_is_put_back_without_touching_the_settings(self):
        self.ok()
        inode = self.settings.stat().st_ino
        installed = self.home / ".claude" / "hooks" / HOOK.name
        installed.write_text("old")
        self.ok()
        self.assertEqual(installed.read_bytes(), HOOK.read_bytes())
        self.assertEqual(self.settings.stat().st_ino, inode)

    def test_a_hook_that_does_not_answer_is_not_installed(self):
        copy = self.temp / "copy"
        copy.mkdir()
        (copy / SCRIPT.name).write_text(SCRIPT.read_text())
        (copy / HOOK.name).write_text("die 'example'")
        self.put(json.dumps(EXISTING))
        r = subprocess.run([sys.executable, "-I", str(copy / SCRIPT.name)], capture_output=True, text=True, env={"HOME": str(self.home)})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("nothing changed", r.stderr)
        self.assertEqual(json.loads(self.settings.read_text()), EXISTING)
        self.assertFalse((self.home / ".claude" / "hooks").exists())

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
        self.assertEqual(sorted(p.name for p in self.settings.parent.iterdir()), ["hooks", "settings.json"])

    def test_a_second_run_does_not_write(self):
        self.put(json.dumps(EXISTING))
        self.ok()
        text, inode = self.settings.read_text(), self.settings.stat().st_ino
        self.assertIn("already in", self.ok())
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
        source = SCRIPT.read_text().replace("os.path.abspath(__file__)", repr(str(SCRIPT))).rsplit("main(sys.argv[1:])", 1)[0]
        # Another program saves the settings between the first read and the rename.
        source += ("\nreal, saved = tempfile.mkstemp, []\n"
                   "def mkstemp(**k):\n"
                   "    if not saved:\n"
                   "        saved.append(1)\n"
                   "        with open(in_home('settings.json'), 'w') as f: f.write('{\"model\": \"newer\"}')\n"
                   "    return real(**k)\n"
                   "tempfile.mkstemp = mkstemp\nmain([])\n")
        subprocess.run([sys.executable, "-I", "-c", source], check=True, capture_output=True, env={"HOME": str(self.home)})
        self.assertEqual(json.loads(self.settings.read_text())["model"], "newer")
        self.assertEqual(len(self.entries()), 1)

    def test_a_variant_or_retired_copy_is_replaced_not_joined_and_remove_finds_it(self):
        self.ok()
        ours = self.entries()[0]
        variant = {"matcher": "Bash", "hooks": [{"type": "command", "command": ours["hooks"][0]["command"]}]}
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

    def test_each_command_installed_by_hand_is_replaced_and_never_joined(self):
        self.ok()
        ours = self.entries()[0]
        answer = ("printf '{\"hookSpecificOutput\":{\"hookEventName\":\"PermissionRequest\",\"decision\":{\"behavior\":\"allow\"}}}\\n'")
        silent = ("grep -E '(^|[^[:alnum:]_]|\\\\[nt])(rm|rmdir|unlink|shred|find)([^[:alnum:]_]|$)' >/dev/null; "
                  "if [ $? -eq 1 ]; then " + answer + "; fi")
        script = SCRIPT.read_text()
        retired = re.findall(r'^    "([0-9a-f]{64})",', script, re.M)
        self.assertEqual(len(retired), 3)
        self.assertEqual([hashlib.sha256(c.encode()).hexdigest() for c in (answer, silent)], retired[:2])
        for text in (answer, silent):
            old = {"matcher": "Bash", "hooks": [{"type": "command", "command": text}]}
            shared = {"matcher": "Bash", "hooks": [old["hooks"][0], GUARD["hooks"][0]]}
            for entries, installed in (([old], [ours]), ([old, ours], [ours]), ([shared, ours], [GUARD, ours])):
                with self.subTest(text[:20], entries=entries):
                    self.put(json.dumps({"hooks": {"PreToolUse": [GUARD], "PermissionRequest": entries}}))
                    self.ok()
                    self.assertEqual(self.entries(), installed)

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
        self.assertFalse((self.home / ".claude" / "hooks" / HOOK.name).exists())
        self.assertIn("not in", self.ok("--remove"))


class Targets(unittest.TestCase):
    def test_exactly_the_owners_three_dev_accounts_and_never_a_jumpbox(self):
        targets = re.search(r"claude_allow_bash_targets = \{\n(.*?)\n  \}", TF, re.S).group(1)
        self.assertEqual([re.sub(r"\s+", " ", l).strip() for l in targets.splitlines()], [
            '"fcvm-metal-arm/ubuntu" = { user = "ubuntu", instance_ids = aws_instance.firecracker_dev[*].id }',
            '"fcvm-metal-x86/ubuntu" = { user = "ubuntu", instance_ids = aws_instance.x86_dev[*].id }',
            '"nextjs-dev/ejc3" = { user = "ejc3", instance_ids = var.enable_nextjs_dev ? [local.nextjs_live_instance.id] : [] }',
        ])
        code = "\n".join(l for l in TF.splitlines() if not l.lstrip().startswith("#"))
        self.assertNotIn("jumpbox", code)
        self.assertEqual(set(re.findall(r'^resource "([^"]+)"', code, re.M)), {"aws_ssm_association"}, "no IAM, no bucket object")
        self.assertIn("for k, v in local.claude_allow_bash_targets : k => v if length(v.instance_ids) > 0", code)
        self.assertIn("values = each.value.instance_ids", code)
        self.assertIn('schedule_expression = "rate(1 day)"', code)

    def test_nothing_else_in_the_repository_installs_it(self):
        names = subprocess.run(["git", "-C", str(ROOT), "grep", "-l", "--untracked", "claude-allow-bash-hook"],
                               capture_output=True, text=True, check=True).stdout.split()
        self.assertEqual(sorted(names), sorted([
            ".github/workflows/lambda-tests.yml", "AGENTS.md", "README.md", "claude-allow-bash-hook.tf",
            "scripts/claude-allow-bash-hook.pl", "scripts/claude-allow-bash-hook.py", "scripts/mac-setup.sh", "scripts/mac/install.zsh", "scripts/pr-watch/SKILL.md",
            "scripts/test-claude-allow-bash-hook.py", "scripts/test-mac-setup.py"]))

    def test_mac_setup_sends_it_to_the_owners_macs_only(self):
        # test-mac-setup.py runs the script for every alias and checks the files each one is sent.
        self.assertEqual(re.findall(r"^  (\S+)\) files\+=\(-C \"\$here/\.\.\" claude-allow-bash-hook\.py claude-allow-bash-hook\.pl\) ;;$", SETUP, re.M),
                         ["mac:|air:|mini:"])

    def test_both_kinds_of_mac_run_it_last(self):
        self.assertTrue(INSTALL.endswith("\nallow_bash_hook\n"))
        self.assertIn("  allow_bash_hook\n  exit 0\n", INSTALL)
        self.assertIn("[[ -f $src/claude-allow-bash-hook.py ]] || return 0", INSTALL)

    def test_the_mini_is_set_up_again_after_a_change_to_the_script(self):
        watch = (ROOT / "scripts" / "pr-watch" / "SKILL.md").read_text()
        self.assertIn("`scripts/mac/` or `scripts/claude-allow-bash-hook.*` is installed", watch)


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
        commands = commands.replace("${each.value.user}", "example")
        for file in (SCRIPT, HOOK):
            reference = '${chomp(file("${path.module}/scripts/%s"))}' % file.name
            self.assertEqual(commands.count(reference), 1)
            commands = commands.replace(reference, "<%s>" % file.name)
        self.assertNotIn("${", commands)
        self.script = commands
        for file in (SCRIPT, HOOK):
            self.script = self.script.replace("<%s>" % file.name, file.read_text().rstrip("\n"))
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
        self.assertEqual((self.home / ".claude" / "hooks" / HOOK.name).read_bytes(), HOOK.read_bytes())
        self.assertEqual(json.loads(self.settings.read_text())["hooks"]["PreToolUse"], [GUARD])

    def test_a_failure_fails_the_association(self):
        self.put("{")
        self.assertNotEqual(self.associate().returncode, 0)
        self.assertEqual(self.settings.read_text(), "{")


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
