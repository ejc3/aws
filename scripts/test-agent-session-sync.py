#!/usr/bin/env python3
"""scripts/agent-session-sync.py: a new repository is noticed fast, and only a real new one.
Offline: real git repositories in a temp directory and a fake launcher."""
import importlib.util
import base64
import fcntl
import gzip
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock
from pathlib import Path

SPEC = importlib.util.spec_from_file_location("ass", Path(__file__).resolve().parent / "agent-session-sync.py")
ass = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ass)

ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")


def git(path, *args):
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, env=ENV)


def mark(path):
    """What an agent does for a folder the user wants to prompt: touch claude-interactive in its git dir."""
    gitdir = subprocess.run(["git", "-C", str(path), "rev-parse", "--absolute-git-dir"], check=True,
                            capture_output=True, text=True, env=ENV).stdout.strip()
    Path(gitdir, "claude-interactive").touch()


def make_repo(root, name, origin="https://github.com/ejc3/example", commit=True, marked=True):
    p = Path(root) / name
    p.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(p)], check=True, env=ENV)
    git(p, "remote", "add", "origin", origin)
    if commit:
        (p / "f").write_text("x")
        git(p, "add", "f")
        git(p, "commit", "-q", "-m", "c")
    if marked:
        (p / ".git" / "claude-interactive").touch()
    return p


class FakeLauncher:
    def __init__(self, claude=True, codex=True):
        self.ok = {"claude": claude, "codex": codex}
        self.calls = []
        self.cheap_retry = {"claude": True}

    def start(self, kind, path):
        self.calls.append((kind, str(path)))
        return self.ok[kind]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = Path(self.tmp) / "home"
        self.home.mkdir()
        self.cfg = {"home": str(self.home), "roots": [str(self.home / "*"), str(self.home / "src" / "*")],
                    "owners": {"ejc3"}, "repos": set(), "state_dir": str(Path(self.tmp) / "state"),
                    "active_dirs": lambda cfg: list(self.active)}
        self.active = []
        self.state = ass.State(os.path.join(self.cfg["state_dir"], "known.json"))
        self.launcher = FakeLauncher()

    def scan(self, now=1000.0, state=None):
        return ass.scan_once(self.cfg, state or self.state, self.launcher, now=now)

    def started(self):
        return sorted({p for _, p in self.launcher.calls})


class FirstRunTests(Base):
    def test_the_first_run_records_existing_repos_and_launches_nothing(self):
        make_repo(self.home, "old")
        self.scan()
        self.assertEqual(self.launcher.calls, [], "boot decided about these; an idle clone must stay skipped")
        self.assertIn(str(self.home / "old"), self.state.known)

    def test_a_repo_that_appears_after_the_first_run_is_launched_once_each(self):
        self.scan()
        r = make_repo(self.home, "fresh")
        self.scan(now=1005)
        self.assertEqual(sorted(self.launcher.calls), [("claude", str(r)), ("codex", str(r))])
        self.scan(now=1010)
        self.scan(now=1015)
        self.assertEqual(len(self.launcher.calls), 2, "handled once, not every tick")

    def test_the_state_survives_a_restart_so_old_repos_are_not_new_again(self):
        make_repo(self.home, "old")
        self.scan()
        again = ass.State(self.state.path)
        self.assertFalse(again.first_run)
        self.scan(now=1100, state=again)
        self.assertEqual(self.launcher.calls, [])


class GhStackLockTests(Base):
    names = ("gh-stack.lock", "gh-stack-operation.lock")

    def legacy_state(self, old_boot, current_boot, known=None):
        path = Path(self.state.path)
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"known": known or {}, "clones": True, "boot_id": old_boot}))
        return ass.State(str(path), boot_id=current_boot)

    def test_a_new_clone_waits_for_each_exclusive_holder_and_starts_once_after_release(self):
        self.scan()
        for name in self.names:
            with self.subTest(lock=name):
                repo = make_repo(self.home, name, marked=False)
                lock = repo / ".git" / name
                with lock.open("w") as owner:
                    fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.scan()
                    self.assertNotIn(str(repo), self.state.known)
                self.launcher.calls.clear()
                self.scan()
                self.scan()
                self.assertTrue(lock.exists())
                self.assertEqual(self.launcher.calls, [("claude", str(repo)), ("codex", str(repo))])

    def test_other_lock_files_still_block_an_unlocked_stack_checkout(self):
        self.scan()
        repo = make_repo(self.home, "locked")
        for name in self.names:
            (repo / ".git" / name).touch()
        for name in ("index.lock", "another-tool.lock"):
            with self.subTest(lock=name):
                lock = repo / ".git" / name
                lock.touch()
                self.scan()
                self.assertEqual(self.launcher.calls, [])
                lock.unlink()
        self.scan()
        self.assertEqual(self.launcher.calls, [("claude", str(repo)), ("codex", str(repo))])

    def test_linked_worktree_defers_to_its_common_stack_operation_lock(self):
        main = make_repo(self.home, "main")
        self.scan()
        worktree = self.home / "marked"
        git(main, "worktree", "add", "-q", "-b", "feature", str(worktree))
        mark(worktree)
        with (main / ".git" / self.names[1]).open("w") as owner:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.scan()
            self.assertEqual(self.launcher.calls, [])
        self.scan()
        self.assertEqual(self.launcher.calls, [("claude", str(worktree)), ("codex", str(worktree))])

    def test_nonregular_advisory_lock_is_treated_as_busy(self):
        repo = make_repo(self.home, "special")
        lock = repo / ".git" / self.names[0]
        lock.symlink_to(repo / "f")
        self.assertFalse(ass.is_finished(repo))
        lock.unlink()
        os.mkfifo(lock)
        self.assertFalse(ass.is_finished(repo))
        lock.unlink()
        lock.mkdir()
        self.assertFalse(ass.is_finished(repo))

    def test_upgrade_seeds_only_previously_blocked_clones_including_held_then_released(self):
        self.state = self.legacy_state("A", "A")
        idle = make_repo(self.home, "idle", marked=False)
        held = make_repo(self.home, "held", marked=False)
        sibling = make_repo(self.home, "ordinary-new", marked=False)
        (idle / ".git" / self.names[0]).touch()
        with (held / ".git" / self.names[1]).open("w") as owner:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.scan()
            for repo in (idle, held):
                self.assertTrue(self.state.known[str(repo)]["seeded"])
            self.assertEqual(self.started(), [str(sibling)])
            self.state = ass.State(self.state.path, boot_id="A")
        self.launcher.calls.clear()
        self.scan()
        self.assertEqual(self.launcher.calls, [])
        new = make_repo(self.home, "after-upgrade", marked=False)
        (new / ".git" / self.names[0]).touch()
        self.scan()
        self.assertEqual(self.launcher.calls, [("claude", str(new)), ("codex", str(new))])

    def test_upgrade_preserves_existing_pending_launch_and_detects_a_known_replacement(self):
        pending = make_repo(self.home, "pending")
        replaced = make_repo(self.home, "replaced")
        (pending / ".git" / self.names[0]).touch()
        ident, uuid = ass.repo_identity(replaced, {})
        Path(replaced).rename(self.tmp + "/saved")
        make_repo(self.home, "replaced")
        (replaced / ".git" / self.names[1]).touch()
        self.state = self.legacy_state("A", "A", {
            str(pending): {"claude": True, "codex": False},
            str(replaced): {"id": ident, "fs_uuid": uuid, "claude": True, "codex": True},
        })
        self.scan()
        self.assertCountEqual(self.launcher.calls, [
            ("codex", str(pending)), ("claude", str(replaced)), ("codex", str(replaced))])

    def test_boot_restores_only_the_checkout_with_a_recent_human_prompt_during_adoption(self):
        self.state = self.legacy_state("A", "B")
        route = make_repo(self.home, "route", marked=False)
        idle = make_repo(self.home, "idle", marked=False)
        for repo in (route, idle):
            for name in self.names:
                (repo / ".git" / name).touch()
        project = self.home / ".claude/projects/route"
        project.mkdir(parents=True)
        prompt = {"type": "user", "cwd": str(route), "origin": {"kind": "human"},
                  "timestamp": datetime.now(timezone.utc).isoformat(),
                  "message": {"role": "user", "content": "show the route"}}
        (project / "session.jsonl").write_text(json.dumps(prompt, separators=(",", ":")) + "\n")
        tool = Path(__file__).with_name("agent-active-dirs.py")
        self.cfg["active_dirs"] = lambda cfg: ass.run_active_dirs(str(tool), cfg["home"])
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home / ".claude")}):
            self.scan()
            self.scan()
        self.assertEqual(self.launcher.calls, [("claude", str(route))])
        for repo in (route, idle):
            self.assertTrue(self.state.known[str(repo)]["seeded"])


class WhatIsNotNewTests(Base):
    def setUp(self):
        super().setUp()
        self.scan()  # past the first run

    def test_an_unmarked_linked_worktree_is_not_new(self):
        main = make_repo(self.home, "main")
        self.scan(now=1005)
        self.launcher.calls.clear()
        wt = self.home / "main-feature"
        git(main, "worktree", "add", "-q", str(wt), "-b", "feature")
        self.assertTrue((wt / ".git").is_file(), "a worktree's .git is a file")
        self.scan(now=1010)
        self.assertEqual(self.launcher.calls, [], "a random worktree must not start sessions")

    def test_an_unmarked_worktree_is_not_a_candidate_and_a_marked_one_is(self):
        main = make_repo(self.home, "main")
        wt = self.home / "main-feature"
        git(main, "worktree", "add", "-q", str(wt), "-b", "feature")
        found = [os.path.basename(p) for p in ass.candidates(self.cfg["roots"])]
        self.assertIn("main", found)
        self.assertNotIn("main-feature", found)
        mark(wt)
        found = [os.path.basename(p) for p in ass.candidates(self.cfg["roots"])]
        self.assertIn("main-feature", found)

    def test_an_unmarked_clone_is_launched(self):
        r = make_repo(self.home, "plain", marked=False)
        self.scan(now=1005)
        self.assertEqual(sorted(self.launcher.calls), [("claude", str(r)), ("codex", str(r))],
                         "every clone gets a session; only worktrees need the marker")

    def test_a_marked_worktree_elsewhere_is_launched_and_takes_the_main_checkout_s_owner(self):
        main = make_repo(self.home, "main", marked=False)
        self.scan(now=1003)                                 # the clone itself gets its session first
        self.launcher.calls.clear()
        wt = Path(self.tmp) / "elsewhere" / "feature"
        git(main, "worktree", "add", "-q", str(wt), "-b", "feature")
        mark(wt)
        self.scan(now=1005)
        self.assertEqual(sorted(self.launcher.calls), [("claude", str(wt)), ("codex", str(wt))])

    def test_a_subagent_worktree_never_counts_even_when_marked(self):
        main = make_repo(self.home, "main", marked=False)
        wt = main / ".claude" / "worktrees" / "agent-1"
        git(main, "worktree", "add", "-q", str(wt), "-b", "agent-1")
        mark(wt)
        self.scan(now=1005)
        self.assertNotIn(str(wt), [p for _, p in self.launcher.calls])
        self.assertEqual(sorted(self.launcher.calls), [("claude", str(main)), ("codex", str(main))],
                         "only the clone itself gets a session")

    def test_nothing_nested_below_a_root_is_scanned(self):
        make_repo(self.home / "projects", "deep")
        self.scan(now=1005)
        self.assertEqual(self.launcher.calls, [])

    def test_a_clone_still_running_is_not_launched(self):
        r = make_repo(self.home, "cloning")
        (r / ".git" / "index.lock").write_text("")
        self.scan(now=1005)
        self.assertEqual(self.launcher.calls, [], "a lock means a clone, fetch or checkout is running")
        (r / ".git" / "index.lock").unlink()
        self.scan(now=1010)
        self.assertEqual(sorted(self.launcher.calls), [("claude", str(r)), ("codex", str(r))])

    def test_a_clone_seen_before_its_origin_is_written_is_rechecked_when_finished(self):
        r = self.home / "cloning"
        subprocess.run(["git", "init", "-q", str(r)], check=True, env=ENV)
        self.scan(now=1005)
        self.assertEqual(self.launcher.calls, [])
        git(r, "remote", "add", "origin", "https://github.com/ejc3/example")
        (r / "f").write_text("x")
        git(r, "add", "f")
        git(r, "commit", "-q", "-m", "clone finished")
        self.scan(now=1010)
        self.assertEqual(sorted(self.launcher.calls), [("claude", str(r)), ("codex", str(r))],
                         "a clone without its origin yet must not be ignored permanently")

    def test_a_repo_with_no_commit_or_no_checkout_yet_is_not_launched(self):
        make_repo(self.home, "empty", commit=False)
        self.scan(now=1005)
        self.assertEqual(self.launcher.calls, [])

    def test_origins_that_are_not_ours_are_ignored(self):
        make_repo(self.home, "other", origin="https://github.com/someone-else/thing")
        make_repo(self.home, "local", origin="/srv/git/local.git")
        make_repo(self.home, "sync", origin="https://github.com/ejc3/claude-code-sync")
        make_repo(self.home, "history", origin="git@github.com:ejc3/claude-code-history.git")
        self.scan(now=1005)
        self.assertEqual(self.launcher.calls, [])

    def test_hidden_directories_are_ignored(self):
        make_repo(self.home, ".cache-repo")
        self.scan(now=1005)
        self.assertEqual(self.launcher.calls, [])


class UpgradeToEveryCloneTests(Base):
    """A state file from the version that needed a marker on every clone: upgrading must not open a session in
    every old clone at once."""

    def old_state(self, known):
        os.makedirs(self.cfg["state_dir"], exist_ok=True)
        path = os.path.join(self.cfg["state_dir"], "known.json")
        with open(path, "w") as fh:
            json.dump({"known": known, "boot_id": "boot-A", "boot": {}}, fh)
        return ass.State(path, boot_id="boot-A")

    def test_the_first_scan_after_the_upgrade_adopts_old_unmarked_clones_without_launching(self):
        old = make_repo(self.home, "old-clone", marked=False)
        state = self.old_state({})
        self.assertFalse(state.clones)
        self.scan(now=1005, state=state)
        self.assertEqual(self.launcher.calls, [], "existing clones are recorded, not launched")
        self.assertTrue(state.known[str(old)].get("seeded"))
        self.assertTrue(ass.State(state.path, boot_id="boot-A").clones, "the adoption is saved")

    def test_a_clone_made_after_the_upgrade_is_launched(self):
        state = self.old_state({})
        self.scan(now=1005, state=state)
        new = make_repo(self.home, "new-clone", marked=False)
        self.scan(now=1010, state=state)
        self.assertEqual(sorted(self.launcher.calls), [("claude", str(new)), ("codex", str(new))])

    def test_a_fresh_state_records_the_new_policy_on_its_first_run(self):
        self.scan(now=1000)
        self.assertTrue(ass.State(self.state.path).clones)


class AdminClonePolicyTests(Base):
    def test_an_admin_clone_waits_for_the_marker_before_both_agents_start(self):
        self.cfg["require_clone_marker"] = True
        self.scan()
        repo = make_repo(self.home, "admin-clone", marked=False)
        self.scan(now=1005)
        self.assertEqual(self.launcher.calls, [])
        mark(repo)
        self.scan(now=1010)
        self.assertEqual(sorted(self.launcher.calls), [("claude", str(repo)), ("codex", str(repo))])

    def test_the_admin_cli_requires_the_marker_for_the_allowed_collaboration_repo(self):
        launcher = ass.Launcher
        ass.Launcher = lambda cfg: self.launcher
        self.addCleanup(setattr, ass, "Launcher", launcher)
        args = ["--home", str(self.home), "--state-dir", self.cfg["state_dir"], "--owner", "ejc3",
                "--repo", "dolphin-labs-hq/dolphin-labs", "--require-clone-marker", "--once"]
        ass.main(args)
        repo = make_repo(self.home, "collaboration", origin="https://github.com/dolphin-labs-hq/dolphin-labs", marked=False)
        ass.main(args)
        self.assertEqual(self.launcher.calls, [], "an allowed origin does not approve startup hooks")
        mark(repo)
        ass.main(args)
        self.assertEqual(sorted(self.launcher.calls), [("claude", str(repo)), ("codex", str(repo))])


class OwnerTests(Base):
    def setUp(self):
        super().setUp()
        self.scan()

    def test_an_exact_extra_repo_is_allowed_without_allowing_its_owner(self):
        self.cfg["repos"] = {"dolphin-labs-hq/dolphin-labs"}
        make_repo(self.home, "dl", origin="https://github.com/dolphin-labs-hq/dolphin-labs.git")
        make_repo(self.home, "other", origin="https://github.com/dolphin-labs-hq/something-else")
        self.scan(now=1005)
        self.assertEqual(self.started(), [str(self.home / "dl")])

    def test_every_origin_form_is_understood(self):
        for url in ("https://github.com/ejc3/x", "https://github.com/ejc3/x.git", "git@github.com:ejc3/x.git",
                    "ssh://git@github.com/ejc3/x"):
            self.assertEqual(ass.parse_origin(url), ("ejc3", "x"), url)
        for url in ("", "https://gitlab.com/ejc3/x", "file:///x", None):
            self.assertIsNone(ass.parse_origin(url), url)

    def test_the_accounts_own_github_login_is_an_allowed_owner(self):
        gh = self.home / ".config" / "gh"
        gh.mkdir(parents=True)
        (gh / "hosts.yml").write_text("github.com:\n    users:\n        CoderColton:\n    user: CoderColton\n")
        self.assertEqual(ass.github_login(str(self.home)), "CoderColton")
        self.assertIn("codercolton", ass.allowed_owners(str(self.home), []))
        (self.home / ".config" / "agent-session-sync").mkdir()
        (self.home / ".config" / "agent-session-sync" / "owners").write_text("# kids\nconnor-org\n")
        self.assertIn("connor-org", ass.allowed_owners(str(self.home), ["ejc3"]))


class RetryAndRemovalTests(Base):
    def setUp(self):
        super().setUp()
        self.scan()

    def test_codex_not_logged_in_does_not_hold_up_claude_and_is_retried_later(self):
        self.launcher.ok["codex"] = False
        r = make_repo(self.home, "fresh")
        self.scan(now=1005)
        self.assertIn(("claude", str(r)), self.launcher.calls)
        self.launcher.calls.clear()
        self.scan(now=1010)
        self.assertEqual(self.launcher.calls, [], "a failed attempt waits before the next one")
        self.launcher.ok["codex"] = True
        self.scan(now=1070)
        self.assertEqual(self.launcher.calls, [("codex", str(r))], "only the missing half is retried")

    def test_no_tmux_server_yet_is_polled_every_tick_not_every_minute(self):
        self.launcher.ok["claude"] = False
        r = make_repo(self.home, "fresh")
        self.scan(now=1005)
        self.launcher.ok["claude"] = True
        self.launcher.calls.clear()
        self.scan(now=1010)  # 5 s later
        self.assertEqual(self.launcher.calls, [("claude", str(r))])

    def test_deleting_and_recloning_is_new_again(self):
        r = make_repo(self.home, "again")
        self.scan(now=1005)
        shutil.rmtree(r)
        self.scan(now=1010)
        self.assertNotIn(str(r), self.state.known)
        self.launcher.calls.clear()
        make_repo(self.home, "again")
        self.scan(now=1015)
        self.assertEqual(len(self.launcher.calls), 2)


class CostTests(Base):
    def test_filesystem_uuid_is_resolved_once_for_repositories_on_the_same_mount(self):
        first = make_repo(self.home, "first")
        second = make_repo(self.home, "second")
        with mock.patch.object(ass, "filesystem_uuid", return_value="disk-A") as resolve:
            self.scan()
        self.assertEqual(resolve.call_count, 1)
        self.assertIn(resolve.call_args.args[0], [str(first / ".git"), str(second / ".git")])
        self.assertEqual([self.state.known[str(p)]["fs_uuid"] for p in (first, second)], ["disk-A", "disk-A"])

    def test_a_handled_repo_costs_no_deeper_check(self):
        self.scan()
        make_repo(self.home, "fresh")
        self.scan(now=1005)
        calls = []
        original = ass.is_finished
        ass.is_finished = lambda p: calls.append(p) or original(p)
        self.addCleanup(setattr, ass, "is_finished", original)
        for i in range(5):
            self.scan(now=1010 + i)
        self.assertEqual(calls, [], "already-handled repos must not spawn git on every tick")


ROOT = Path(__file__).resolve().parent.parent


class WiringTests(unittest.TestCase):
    """Every box that keeps remote-control sessions installs the SAME script and unit."""

    def read(self, name):
        return (ROOT / name).read_text()

    def test_metal_nextjs_and_the_jumpbox_script_install_the_same_snippet(self):
        for f in ("claude-remote-control.tf", "nextjs-user-data.tf", "jumpbox2-user-data.tf"):
            self.assertIn("${local.agent_session_sync_install}", self.read(f), f)
        snippet = self.read("agent-session-sync.tf")
        self.assertIn('scripts/agent-session-sync.py', snippet)
        self.assertIn('scripts/agent-session-sync@.service', snippet)

    def test_the_accounts_that_get_one(self):
        tf = self.read("nextjs-user-data.tf")
        self.assertIn('systemctl enable "agent-session-sync@$u.service"', tf)
        self.assertIn('local.nextjs_codex_seed_users', tf[tf.index('agent-session-sync@$u.service') - 400:tf.index('agent-session-sync@$u.service')])
        self.assertIn("agent_session_sync_enable_ubuntu", self.read("claude-remote-control.tf"))
        self.assertIn("agent_session_sync_enable_admin", self.read("jumpbox2-user-data.tf"))

    def test_a_running_jumpbox_converges_through_a_reviewed_step(self):
        tf = self.read("agent-session-sync.tf")
        block = tf[tf.index('resource "terraform_data" "admin_agent_session_sync"'):]
        for trigger in ("local.admin_tmux_boxes", "agent-session-sync.py", "agent-session-sync@.service",
                        "ssm-agent-session-sync.sh", "local.agent_session_sync_admin_args"):
            self.assertIn(trigger, block)

    def test_both_admin_entry_paths_require_clone_markers_and_dev_boxes_keep_the_default(self):
        tf = self.read("agent-session-sync.tf")
        self.assertIn('agent_session_sync_admin_args = "${local.agent_session_sync_ubuntu_args} --require-clone-marker"', tf)
        admin = tf.split('resource "terraform_data" "admin_agent_session_sync"', 1)[1]
        self.assertIn("for_each = local.admin_tmux_boxes", admin)
        self.assertEqual(admin.count("local.agent_session_sync_admin_args"), 2, "trigger and SSM environment")
        self.assertNotIn("local.agent_session_sync_ubuntu_args", admin)
        enable = tf.split("agent_session_sync_enable_admin = replace(", 1)[1].split("\n  )", 1)[0]
        for value in ("local.agent_session_sync_enable_ubuntu", "local.agent_session_sync_ubuntu_args", "local.agent_session_sync_admin_args"):
            self.assertIn(value, enable)
        boot = self.read("jumpbox2-user-data.tf")
        self.assertEqual(boot.count("content      = local.jumpbox_2_user_data"), 2, "both admin S3 boot objects")
        self.assertIn("${local.agent_session_sync_enable_admin}", boot)
        self.assertNotIn("${local.agent_session_sync_enable_ubuntu}", boot)
        self.assertLess(boot.index("${local.agent_session_sync_prepare_admin}"), boot.index("${local.agent_session_sync_install}"))
        self.assertNotIn("agent_session_sync_enable_admin", self.read("claude-remote-control.tf"))

    def test_the_unit_never_takes_a_session_with_it(self):
        unit = self.read("scripts/agent-session-sync@.service")
        self.assertIn("KillMode=process", unit)
        self.assertIn("Restart=always", unit)
        self.assertIn("NoNewPrivileges=yes", unit)
        self.assertNotRegex(unit, r"KillMode=control-group")

    def test_policy_is_the_owners_repos_never_an_org_wildcard(self):
        tf = self.read("agent-session-sync.tf")
        self.assertIn('agent_session_sync_ubuntu_args = "--owner ejc3 --repo dolphin-labs-hq/dolphin-labs"', tf)
        self.assertNotRegex(tf, r"--owner\s+dolphin-labs")

    def test_the_scan_interval_is_inside_the_fifteen_second_goal(self):
        text = (ROOT / "scripts" / "agent-session-sync.py").read_text()
        import re as _re
        interval = float(_re.search(r'"--interval", type=float, default=([0-9.]+)', text).group(1))
        self.assertLessEqual(interval, 5.0, "scan + ~1s launch must stay well under 15s")


class MetalCheckoutPolicyTests(Base):
    def test_live_upgrade_preserves_ignored_clones_and_only_restores_recent_maps_on_reboot(self):
        url = "https://github.com/dolphin-labs-hq/dolphin-maps.git"
        dirs = {key: make_repo(self.home, key, origin=url, marked=False)
                for key in ("route", "route-idle", "route-retired")}
        other = make_repo(self.home, "other", origin="https://github.com/dolphin-labs-hq/unapproved")
        policy = Path(self.tmp, "metal-repos")
        args = ["--once", "--home", str(self.home), "--owner", "ejc3", "--repo", "dolphin-labs-hq/dolphin-labs"]
        current_boot = "before"
        active = [str(dirs["route"]), str(dirs["route-retired"]), str(other)]

        def tick(*extra):
            with mock.patch.object(ass, "METAL_REPOS_FILE", str(policy), create=True), \
                    mock.patch.object(ass, "current_boot_id", return_value=current_boot), \
                    mock.patch.object(ass, "Launcher", return_value=self.launcher), \
                    mock.patch.object(ass.ClaudeRetirement, "tick"), \
                    mock.patch.object(ass, "run_active_dirs", return_value=active):
                self.assertEqual(ass.main(args + list(extra)), 0)

        tick()
        # Another ignored clone arrived after the watcher's first scan (the real route-* history).
        make_repo(self.home, "route-historical", origin=url, marked=False)
        tick()
        self.assertFalse(self.launcher.calls)
        policy.write_text("dolphin-labs-hq/dolphin-labs\ndolphin-labs-hq/dolphin-maps\n")
        Path(ass.retirement_marker(str(dirs["route-retired"]), str(self.home))).touch()
        tick()  # previous watcher argv, same boot, new root-owned file
        self.assertFalse(self.launcher.calls)
        current_boot = "after"
        tick()
        self.assertEqual(self.launcher.calls, [("claude", str(dirs["route"]))])
        self.launcher.calls.clear()
        tick()
        self.assertFalse(self.launcher.calls)
        fresh = make_repo(self.home, "new-map", origin=url, marked=False)
        tick()
        self.assertEqual(sorted(self.launcher.calls), [("claude", str(fresh)), ("codex", str(fresh))])

        # Admin policy remains unchanged even if a metal policy file is present.
        self.launcher.calls.clear()
        current_boot = "admin"
        tick("--require-clone-marker")
        self.assertFalse(self.launcher.calls)

    def test_unrelated_gh_login_does_not_release_old_ignored_collaboration_clones(self):
        self.cfg.update(owners_extra=["ejc3"], owners_sig=ass.owners_signature(str(self.home)))
        self.scan()
        url = "git@github.com:dolphin-labs-hq/dolphin-maps.git"
        old = make_repo(self.home, "route-historical", origin=url, marked=False)
        self.scan(now=1005)
        self.assertTrue(self.state.known[str(old)]["ignored"])
        self.cfg["repos"] = {"dolphin-labs-hq/dolphin-maps"}
        gh = self.home / ".config" / "gh"
        gh.mkdir(parents=True)
        (gh / "hosts.yml").write_text("github.com:\n    user: another-account\n")
        self.scan(now=1010)
        self.assertFalse(self.launcher.calls)


class RebootTests(Base):
    """tmux windows do not survive a reboot but known.json does: what the watcher launched is launched again."""

    def state_for(self, boot):
        return ass.State(os.path.join(self.cfg["state_dir"], "known.json"), boot_id=boot)

    def setUp(self):
        super().setUp()
        self.state = self.state_for("boot-A")
        self.scan()
        self.fresh = make_repo(self.home, "fresh")
        self.scan(now=1005, state=self.state)          # launched by the watcher: claude and codex done
        self.launcher.calls.clear()

    def test_a_restart_of_the_watcher_on_the_same_boot_relaunches_nothing(self):
        state = self.state_for("boot-A")
        self.assertFalse(state.rebooted)
        self.scan(now=2000, state=state)
        self.assertEqual(self.launcher.calls, [])

    def test_after_a_reboot_claude_starts_in_the_active_folders_only_and_codex_is_left_alone(self):
        idle = make_repo(self.home, "idle", marked=False)
        self.scan(now=1010, state=self.state)          # a clone from before the reboot that nobody prompted
        self.launcher.calls.clear()
        self.active = [str(self.fresh)]               # agent-active-dirs: prompted or marked in 30 days
        state = self.state_for("boot-B")
        self.assertTrue(state.rebooted)
        self.scan(now=2000, state=state)
        self.assertEqual(self.launcher.calls, [("claude", str(self.fresh))], "Codex threads live in Codex, not tmux")
        self.assertNotIn(str(idle), [p for _, p in self.launcher.calls])

    def test_a_folder_the_watcher_launched_but_nobody_prompted_stays_closed_after_a_reboot(self):
        self.active = []
        self.scan(now=2000, state=self.state_for("boot-B"))
        self.assertEqual(self.launcher.calls, [], "no session activity in 30 days: not reopened")

    def test_legacy_device_renumbering_on_reboot_restores_only_the_active_claude_window(self):
        idle = make_repo(self.home, "idle", marked=False)
        self.scan(now=1010)
        self.launcher.calls.clear()
        self.active = [str(self.fresh)]
        for repo in (self.fresh, idle):
            st = (repo / ".git").stat()
            entry = self.state.known[str(repo)]
            entry["id"] = [st.st_dev + 1, st.st_ino]
            entry.pop("fs_uuid", None)  # state written by the deployed watcher before the reboot
        self.state.save()

        self.scan(now=2000, state=self.state_for("boot-B"))
        self.assertEqual(self.launcher.calls, [("claude", str(self.fresh))])
        self.launcher.calls.clear()
        self.scan(now=2100, state=self.state_for("boot-B"))
        self.assertEqual(self.launcher.calls, [], "migration survives a same-boot service restart")

    def test_a_replacement_clone_is_new_even_when_the_filesystem_was_renumbered_during_upgrade(self):
        entry = self.state.known[str(self.fresh)]
        entry.pop("fs_uuid", None)
        entry["id"][0] += 1
        self.state.save()
        self.fresh.rename(Path(self.tmp) / "old-checkout")  # keep the old inode allocated
        replacement = make_repo(self.home, self.fresh.name, marked=False)
        self.assertNotEqual(entry["id"][1], (replacement / ".git").stat().st_ino)
        self.scan(now=2000, state=self.state_for("boot-B"))
        self.assertEqual(sorted(self.launcher.calls), [("claude", str(replacement)), ("codex", str(replacement))])

    def test_an_active_folder_that_is_not_allowed_is_not_launched(self):
        other = make_repo(self.home, "theirs", origin="https://github.com/someone-else/x", marked=False)
        self.active = [str(other)]
        self.scan(now=2000, state=self.state_for("boot-B"))
        self.assertEqual(self.launcher.calls, [])

    def test_it_is_done_once_a_window_closed_afterwards_stays_closed(self):
        self.active = [str(self.fresh)]
        state = self.state_for("boot-B")
        self.scan(now=2000, state=state)
        self.launcher.calls.clear()
        self.scan(now=2100, state=state)
        self.assertEqual(self.launcher.calls, [])
        self.assertEqual(self.state_for("boot-B").rebooted, False, "the new boot id was saved")

    def test_with_no_tmux_server_yet_the_boot_launch_is_retried_every_tick_and_survives_a_restart(self):
        self.active = [str(self.fresh)]
        self.launcher.ok["claude"] = False            # cheap_retry: no tmux server yet (a jumpbox after a reboot)
        state = self.state_for("boot-B")
        self.scan(now=2000, state=state)
        self.scan(now=2001, state=state)
        self.assertEqual(self.launcher.calls.count(("claude", str(self.fresh))), 2)
        self.launcher.ok["claude"] = True
        self.launcher.calls.clear()
        restarted = self.state_for("boot-B")         # the watcher restarts on the same boot
        self.assertFalse(restarted.rebooted)
        self.scan(now=2002, state=restarted)
        self.assertEqual(self.launcher.calls, [("claude", str(self.fresh))], "the pending launch was kept on disk")

    def test_an_older_state_file_without_a_boot_id_is_not_taken_for_a_reboot(self):
        path = os.path.join(self.cfg["state_dir"], "known.json")
        import json as _json
        data = _json.load(open(path))
        data.pop("boot_id")
        _json.dump(data, open(path, "w"))
        self.assertFalse(self.state_for("boot-Z").rebooted)


class ClaudeRetirementTests(Base):
    def setUp(self):
        super().setUp()
        config = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home / ".claude")})
        config.start()
        self.addCleanup(config.stop)

    def eligibility(self, folder, age, *, pane_age=None, process_age=None, bridge_age=None,
                    message=False, registry_ticks=str):
        now = 2_000_000_000
        sid = "7cbaad62-68fd-410b-8ef1-d9219f643513"
        launch = "c71d1421-bf8b-4d78-97ce-f83876c83cf5"
        watcher = ass.ClaudeRetirement(self.cfg)
        root = Path(watcher.root)
        transcript = root / "projects" / ("-" + folder.name) / (sid + ".jsonl")
        transcript.parent.mkdir(parents=True, exist_ok=True)
        if message:
            transcript.write_text('{"type":"user","message":{"role":"user"}}\n')
        elif bridge_age is not None:
            when = ass.datetime.datetime.fromtimestamp(now - bridge_age, ass.datetime.timezone.utc)
            transcript.write_text(json.dumps({"type": "system", "subtype": "bridge_status",
                                              "timestamp": when.isoformat(), "sessionId": sid}) + "\n")
        else:
            transcript.write_bytes(b"")
        with subprocess.Popen(["sleep", "60"], cwd=folder) as child:
            try:
                _, ticks = ass.linux_process(child.pid)
                registry = root / "sessions"
                registry.mkdir(exist_ok=True)
                (registry / f"{child.pid}.json").write_text(json.dumps({
                    "pid": child.pid, "cwd": str(folder), "sessionId": sid, "status": "idle",
                    "startedAt": (now - age) * 1000, "procStart": registry_ticks(ticks), "statusUpdatedAt": now * 1000,
                }))
                fields = ("@1", "%1", str(os.getpid()), "1", "0", launch,
                          str(now - (age if pane_age is None else pane_age)), sid, "",
                          "resume" if bridge_age is not None else "startup", str(folder), str(transcript))
                uptime = ticks / os.sysconf("SC_CLK_TCK") + (age if process_age is None else process_age)
                with mock.patch.object(ass, "linux_uptime", return_value=uptime):
                    return watcher.eligible(fields, now)
            finally:
                child.terminate()

    def test_only_unused_linked_worktrees_qualify_after_two_days(self):
        main = make_repo(self.home, "main")
        worktree = self.home / "linked"
        git(main, "worktree", "add", "-q", str(worktree), "-b", "linked")
        two_days = 48 * 3600
        self.assertIsNone(self.eligibility(worktree, two_days - 1))
        self.assertIsNotNone(self.eligibility(worktree, two_days + 1))
        self.assertIsNone(self.eligibility(worktree, two_days + 1, process_age=60))
        self.assertIsNone(self.eligibility(worktree, two_days + 1, pane_age=60))
        self.assertIsNone(self.eligibility(worktree, two_days + 1, message=True))
        self.assertIsNone(self.eligibility(worktree, 60, bridge_age=two_days - 1))
        self.assertIsNotNone(self.eligibility(worktree, 60, bridge_age=two_days + 1))
        self.assertIsNone(self.eligibility(main, 60, bridge_age=two_days + 1))
        self.assertIsNone(self.eligibility(main, two_days + 1))
        self.assertIsNotNone(self.eligibility(main, 7 * 86400 + 1, registry_ticks=int))
        self.assertIsNone(self.eligibility(main, 7 * 86400 + 1, registry_ticks=lambda t: str(t + 1)))
        prior = self.home / ".claude" / "projects" / "-linked" / "469463d6-fc76-4ddd-9fa6-2d2d7b907abf.jsonl"
        prior.write_text('{"type":"assistant","message":{}}\n')
        self.assertIsNone(self.eligibility(worktree, 8 * 86400))

    def test_retirement_only_mode_does_not_discover_or_launch_repositories(self):
        make_repo(self.home, "should-not-be-discovered")
        self.assertEqual(ass.main(["--retire-claude-only", "--once", "--home", str(self.home),
                                   "--tmux", "/bin/false"]), 0)
        self.assertFalse((self.home / ".local" / "state" / "agent-session-sync").exists())

    def retire(self, path):
        marker = Path(ass.retirement_marker(str(path), str(self.home)))
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        return marker

    def test_lost_tmux_close_reply_keeps_the_pending_retirement(self):
        folder = make_repo(self.home, "empty")
        launch = "c71d1421-bf8b-4d78-97ce-f83876c83cf5"
        sid = "7cbaad62-68fd-410b-8ef1-d9219f643513"
        transcript = self.home / ".claude" / "projects" / "example" / (sid + ".jsonl")
        fields = ("@1", "%1", "120", "1", "0", launch, "1", sid, "", "startup", str(folder), str(transcript))
        proof = (*fields, 123, 456, 789, 42, 43)
        r = ass.ClaudeRetirement(self.cfg)
        with mock.patch.object(r, "eligible", return_value=proof), mock.patch.object(r, "tmux", side_effect=[
                subprocess.CompletedProcess([], 0, "\t".join(fields) + "\n"),
                subprocess.TimeoutExpired(["tmux", "if-shell"], timeout=5),
        ]):
            with self.assertRaises(subprocess.TimeoutExpired):
                r.retire_locked(proof, now=900000)
        self.assertTrue(ass.claude_retired(folder, self.home))

    def test_only_the_same_launch_can_recover_an_intent_after_a_watcher_crash(self):
        folder = make_repo(self.home, "empty")
        marker = ass.retirement_marker(folder, self.home)
        launch = "c71d1421-bf8b-4d78-97ce-f83876c83cf5"
        sid = "7cbaad62-68fd-410b-8ef1-d9219f643513"
        transcript = self.home / ".claude" / "projects" / "example" / (sid + ".jsonl")
        args = (sid, "startup", str(transcript))
        first = ass.retirement_intent(marker, launch, *args)
        self.assertTrue(ass.claude_retired(folder, self.home))
        self.assertIsNone(ass.retirement_intent(marker, "another-launch", *args))
        self.assertTrue(os.path.samestat(first, ass.retirement_intent(marker, launch, *args)))
        # A crash after writing intent, then a prompt before reboot, must not
        # block the next boot's automatic launch when no tmux latch survives.
        transcript.parent.mkdir(parents=True)
        transcript.write_text('{"type":"user","message":{}}\n')
        self.assertFalse(ass.claude_retired(folder, self.home))
        ass.write_marker(marker, b"retired\n", replace=True)
        self.assertTrue(ass.claude_retired(folder, self.home), "a confirmed close stays retired")

    def test_sibling_message_after_a_worktree_retirement_intent_allows_boot(self):
        main = make_repo(self.home, "main")
        linked = self.home / "linked"
        git(main, "worktree", "add", "-q", str(linked), "-b", "linked")
        launch = "c71d1421-bf8b-4d78-97ce-f83876c83cf5"
        sid = "7cbaad62-68fd-410b-8ef1-d9219f643513"
        project = self.home / ".claude" / "projects" / "linked"
        project.mkdir(parents=True)
        transcript = project / (sid + ".jsonl")
        transcript.touch()
        marker = ass.retirement_marker(linked, self.home)
        ass.retirement_intent(marker, launch, sid, "resume", str(transcript))
        self.assertTrue(ass.claude_retired(linked, self.home))
        (project / (launch + ".jsonl")).write_text('{"type":"user","message":{}}\n')
        self.assertFalse(ass.claude_retired(linked, self.home))

    def test_retiring_a_linked_worktree_does_not_retire_its_main_checkout_or_sibling(self):
        main = make_repo(self.home, "main")
        retired = self.home / "retired"
        sibling = self.home / "sibling"
        git(main, "worktree", "add", "-q", str(retired), "-b", "retired")
        git(main, "worktree", "add", "-q", str(sibling), "-b", "sibling")
        marker = self.retire(retired)
        gitdir = subprocess.run(["git", "-C", str(retired), "rev-parse", "--absolute-git-dir"],
                                check=True, capture_output=True, text=True, env=ENV).stdout.strip()
        self.assertEqual(marker, Path(gitdir, "claude-remote-retired"))
        self.assertTrue(ass.claude_retired(str(retired), str(self.home)))
        self.assertFalse(ass.claude_retired(str(main), str(self.home)))
        self.assertFalse(ass.claude_retired(str(sibling), str(self.home)))

    def test_non_git_retirement_stays_in_user_state_and_does_not_follow_replacement(self):
        folder = self.home / "folder"
        folder.mkdir()
        marker = self.retire(folder)
        self.assertTrue(marker.is_relative_to(self.home / ".local" / "state"))
        self.assertEqual(list(folder.iterdir()), [])
        self.assertTrue(ass.claude_retired(str(folder), str(self.home)))
        folder.rename(self.home / "original")
        folder.mkdir()
        self.assertFalse(ass.claude_retired(str(folder), str(self.home)))

    def test_retired_new_checkout_seeds_codex_only_and_stays_closed_after_watcher_restart(self):
        self.scan()
        retired = make_repo(self.home, "retired")
        self.retire(retired)
        other = make_repo(self.home, "other")
        self.scan(now=1005)
        self.assertCountEqual(self.launcher.calls, [("codex", str(retired)), ("claude", str(other)),
                                                     ("codex", str(other))])
        self.launcher.calls.clear()
        self.scan(now=1200, state=ass.State(self.state.path))
        self.assertEqual(self.launcher.calls, [])

    def test_retiring_an_already_queued_boot_launch_prevents_it_after_watcher_restart(self):
        retired = make_repo(self.home, "retired")
        other = make_repo(self.home, "other")
        boot_a = ass.State(self.state.path, boot_id="boot-A")
        self.scan(state=boot_a)
        self.active = [str(retired), str(other)]
        self.launcher.ok["claude"] = False  # tmux is not up yet, so both folders remain pending
        self.scan(now=2000, state=ass.State(boot_a.path, boot_id="boot-B"))
        self.assertCountEqual(self.launcher.calls, [("claude", str(retired)), ("claude", str(other))])
        self.retire(retired)
        self.launcher.calls.clear()
        self.launcher.ok["claude"] = True
        self.scan(now=2005, state=ass.State(boot_a.path, boot_id="boot-B"))
        self.assertEqual(self.launcher.calls, [("claude", str(other))])

    def test_retirement_does_not_follow_a_replacement_checkout_at_the_same_path(self):
        self.scan()
        retired = make_repo(self.home, "replace-me")
        self.retire(retired)
        self.scan(now=1005)
        self.assertEqual(self.launcher.calls, [("codex", str(retired))])
        retired.rename(Path(self.tmp) / "original")  # keep the old git dir alive with a different inode
        replacement = make_repo(self.home, "replace-me")
        self.assertFalse(ass.claude_retired(str(replacement), str(self.home)))
        self.launcher.calls.clear()
        self.scan(now=1010)
        self.assertCountEqual(self.launcher.calls, [("claude", str(replacement)), ("codex", str(replacement))])


class EmptyTranscriptTests(Base):
    def setUp(self):
        super().setUp()
        self.root = self.home / ".claude"
        self.sid = "7cbaad62-68fd-410b-8ef1-d9219f643513"
        self.transcript = self.root / "projects" / "-test-project" / (self.sid + ".jsonl")
        self.transcript.parent.mkdir(parents=True)

    def empty(self, path=None, sid=None):
        return ass.empty_transcript(str(path or self.transcript), str(self.root), sid or self.sid)

    def write(self, *records):
        self.transcript.write_text("".join(json.dumps(record) + "\n" for record in records))

    def test_absent_empty_and_metadata_only_transcripts_qualify(self):
        self.assertTrue(self.empty())
        self.transcript.touch()
        self.assertTrue(self.empty())
        self.write({"type": "file-history-snapshot", "messageId": "snapshot-1", "snapshot": {}})
        self.assertTrue(self.empty())

    def test_old_bridge_bookkeeping_can_age_a_resumed_empty_conversation(self):
        leaf = "c71d1421-bf8b-4d78-97ce-f83876c83cf5"
        self.write({"type": "system", "subtype": "bridge_status", "uuid": leaf,
                    "sessionId": self.sid, "timestamp": "2026-10-20T00:00:00Z"},
                   {"type": "last-prompt", "sessionId": self.sid, "leafUuid": leaf})
        empty, exists, first_bridge = ass.transcript_evidence(str(self.transcript), str(self.root), self.sid)
        self.assertTrue(empty and exists)
        self.assertEqual(first_bridge, 1792454400)
        self.write({"type": "last-prompt", "sessionId": self.sid, "leafUuid": leaf})
        self.assertFalse(self.empty(), "the pointer must resolve to known bookkeeping")

    def test_any_conversation_record_prevents_retirement_even_without_visible_text(self):
        for role in ("user", "assistant", "system"):
            with self.subTest(role=role):
                self.write({"type": "file-history-snapshot", "snapshot": {}},
                           {"type": role, "message": {"role": role, "content": []}})
                self.assertFalse(self.empty())
        self.write({"type": "queue-operation", "operation": "enqueue", "sessionId": self.sid})
        self.assertFalse(self.empty(), "a pending turn is evidence of activity")

    def test_native_disconnect_warning_is_bookkeeping_but_other_cli_warnings_preserve_the_session(self):
        warning = {"type": "system", "subtype": "informational", "level": "warning", "entrypoint": "cli",
                   "sessionId": self.sid, "isMeta": False, "isSidechain": False,
                   "content": "Remote Control disconnected — OAuth token unavailable — run /login to restore Remote Control"}
        self.write(warning)
        self.assertTrue(self.empty())
        self.write(dict(warning, content="Remote Control disconnected — a message is waiting"))
        self.assertFalse(self.empty())
        self.write(dict(warning, message={"role": "user"}))
        self.assertFalse(self.empty())

    def test_unknown_or_unreadable_records_are_not_assumed_empty(self):
        for raw in (b'{"type":"future-event"}\n', b'{"type":\n', b'[]\n', b'\xff\n',
                    b'{"type":"file-history-snapshot","message":{}}\n',
                    b'{"type":"file-history-snapshot","sessionId":"ac984442-bdc1-4657-8fda-c7251e2e33b4"}\n'):
            with self.subTest(raw=raw):
                self.transcript.write_bytes(raw)
                self.assertFalse(self.empty())
        self.transcript.unlink()
        self.transcript.mkdir()
        self.assertFalse(self.empty(), "a directory is not an empty transcript")

    def test_missing_file_cannot_qualify_at_an_unsafe_path_or_for_a_different_session(self):
        self.assertFalse(self.empty(path=self.root / "not-projects" / self.transcript.name))
        self.assertFalse(self.empty(path=self.transcript.with_name("other.jsonl")))
        self.assertFalse(self.empty(sid="other"))
        outside = self.home / "external"
        outside.mkdir()
        self.transcript.parent.rmdir()
        self.transcript.parent.symlink_to(outside, target_is_directory=True)
        self.assertFalse(self.empty(), "a symlinked project cannot prove absence in the managed project")
        self.transcript.parent.unlink()
        self.transcript.parent.mkdir()
        self.transcript.symlink_to(outside / self.transcript.name)
        self.assertFalse(self.empty(), "a dangling transcript symlink cannot prove absence")


class WorktreeTranscriptHistoryTests(Base):
    def setUp(self):
        super().setUp()
        self.root = self.home / ".claude"
        self.project = self.root / "projects" / "worktree"
        self.project.mkdir(parents=True)
        self.folder = str(self.home / "worktree")
        self.active = self.project / "7cbaad62-68fd-410b-8ef1-d9219f643513.jsonl"
        self.earlier = self.project / "ac984442-bdc1-4657-8fda-c7251e2e33b4.jsonl"

    def other_sessions_empty(self):
        return ass.other_sessions_empty(str(self.active), str(self.root), self.folder)

    def test_subdirectory_prompt_protects_worktree_even_if_root_project_is_absent(self):
        child = self.project.with_name(self.project.name + "-src")
        child.mkdir()
        self.project.rmdir()
        prior = child / self.earlier.name
        prior.write_text(json.dumps({"type": "user", "cwd": self.folder + "/src", "message": {}}))
        self.assertFalse(self.other_sessions_empty())
        # Claude encodes both / and - as a dash. A session with an authoritative outside cwd is unrelated.
        prior.write_text(json.dumps({"type": "user", "cwd": self.folder + "-src", "message": {}}))
        self.assertTrue(self.other_sessions_empty())
        prior.write_text(json.dumps({"type": "user", "message": {}}))
        self.assertFalse(self.other_sessions_empty())
        prior.unlink()
        index = child / "sessions-index.json"
        index.write_text(json.dumps({"entries": [{"messageCount": 1, "projectPath": self.folder + "/src"}]}))
        self.assertFalse(self.other_sessions_empty())
        index.write_text(json.dumps({"entries": [{"messageCount": 1, "projectPath": self.folder + "-src"}]}))
        self.assertTrue(self.other_sessions_empty())

    def test_prefix_neighbor_with_mixed_cwds_keeps_worktree(self):
        child = self.project.with_name(self.project.name + "-lib")
        child.mkdir()
        rows = [{"type": "assistant", "cwd": self.folder + suffix, "message": {}}
                for suffix in ("-lib", "/lib")]
        (child / self.earlier.name).write_text("\n".join(map(json.dumps, rows)))
        self.assertFalse(self.other_sessions_empty())

    def test_prior_conversation_protects_only_its_project(self):
        self.earlier.write_text('{"type":"assistant","message":{}}\n')
        self.assertFalse(self.other_sessions_empty())
        sibling = self.project.with_name("other-worktree")
        sibling.mkdir()
        self.earlier.rename(sibling / self.earlier.name)
        self.assertTrue(self.other_sessions_empty())

    def test_blank_bookkeeping_sibling_and_absent_project_allow_retirement(self):
        self.earlier.write_text('{"type":"file-history-snapshot","snapshot":{}}\n')
        self.assertTrue(self.other_sessions_empty())
        self.earlier.unlink()
        self.project.rmdir()
        self.assertTrue(self.other_sessions_empty())

    def test_prior_use_in_index_survives_transcript_cleanup(self):
        index = self.project / "sessions-index.json"
        index.write_text(json.dumps({"entries": [{"sessionId": self.earlier.stem, "messageCount": 1}]}))
        self.assertFalse(self.other_sessions_empty())
        index.write_text('{"entries":[]}')
        self.assertTrue(self.other_sessions_empty())
        index.write_text('{"newSchema":[]}')
        self.assertFalse(self.other_sessions_empty())
        index.write_text('[' * 2000 + ']' * 2000)
        self.assertFalse(self.other_sessions_empty())

    def test_unsafe_large_or_unrecognized_sibling_preserves_worktree(self):
        self.earlier.symlink_to(self.home / "missing")
        self.assertFalse(self.other_sessions_empty())
        self.earlier.unlink()
        self.earlier.write_text('{"type":"unknown"}\n')
        self.assertFalse(self.other_sessions_empty())
        self.earlier.write_bytes(b' ' * (1024**2 + 1))
        self.assertFalse(self.other_sessions_empty())


class TrustKeeperTests(Base):
    """A running Claude rewrites ~/.claude.json from its cached copy and drops a trust entry added meanwhile."""

    def write(self, projects):
        import json as _json
        (self.home / ".claude.json").write_text(_json.dumps({"projects": projects, "other": {"keep": 1}}))

    def read(self):
        import json as _json
        return _json.loads((self.home / ".claude.json").read_text())

    def test_a_trust_entry_another_session_overwrote_is_put_back(self):
        repo = str(self.home / "fresh")
        self.write({repo: {"hasTrustDialogAccepted": True}})
        state = ass.State(os.path.join(self.cfg["state_dir"], "known.json"))
        ass.keep_trust(str(self.home), [repo], state)                    # first look: all present, nothing written
        self.write({})                                                   # a running Claude drops it
        os.utime(self.home / ".claude.json", ns=(1, 2_000_000_000))      # (and its mtime moves)
        ass.keep_trust(str(self.home), [repo], state)
        self.assertIn(repo, self.read()["projects"], "the dropped entry was not put back")
        self.assertIs(self.read()["projects"][repo]["hasTrustDialogAccepted"], True)
        self.assertEqual(self.read()["other"], {"keep": 1}, "everything else in the file is preserved")

    def test_an_idle_tick_is_one_stat_and_writes_nothing(self):
        repo = str(self.home / "fresh")
        self.write({repo: {"hasTrustDialogAccepted": True}})
        state = ass.State(os.path.join(self.cfg["state_dir"], "known.json"))
        ass.keep_trust(str(self.home), [repo], state)
        before = (self.home / ".claude.json").stat().st_mtime_ns
        for _ in range(5):
            ass.keep_trust(str(self.home), [repo], state)
        self.assertEqual((self.home / ".claude.json").stat().st_mtime_ns, before)
        calls = []
        real = ass.trust_repos
        ass.trust_repos = lambda *a: calls.append(a) or 0
        self.addCleanup(setattr, ass, "trust_repos", real)
        ass.keep_trust(str(self.home), [repo], state)
        self.assertEqual(calls, [], "an unchanged file is not even read")

    def test_the_scan_keeps_trust_for_repos_it_launched_but_not_for_ones_it_never_launched(self):
        old = self.home / "old"
        self.scan()
        fresh = make_repo(self.home, "fresh")
        self.write({})
        self.scan(now=1005)
        self.assertIn(str(fresh), self.read()["projects"])
        self.assertNotIn(str(old), self.read()["projects"])
        self.write({})
        os.utime(self.home / ".claude.json", ns=(1, 3_000_000_000))
        self.scan(now=1010)
        self.assertIs(self.read()["projects"][str(fresh)]["hasTrustDialogAccepted"], True)


class ClaudeLauncherTests(Base):
    """t-claude is found on EVERY attempt: not being installed yet must never read as 'nothing to do'."""

    def setUp(self):
        super().setUp()
        self.cfg.update({"t_claude_arg": "auto", "tmux": "tmux"})
        self.launcher = ass.Launcher(self.cfg)
        self.launcher.tmux_up = lambda: True
        self.launcher.claude_logged_in = lambda: True
        self.looked = []
        real = ass.find_t_claude
        ass.find_t_claude = lambda home, given: self.looked.append(home) or None
        self.addCleanup(setattr, ass, "find_t_claude", real)

    def test_a_missing_t_claude_is_a_retry_not_a_completion(self):
        self.assertFalse(self.launcher.start_claude(str(self.home / "x")))
        self.assertEqual(len(self.looked), 1)

    def test_the_scan_keeps_asking_until_it_is_installed(self):
        self.scan()
        make_repo(self.home, "fresh")
        for tick in range(3):
            self.scan(now=1005 + tick)                    # claude retries every tick while no tmux/launcher
        entry = self.state.known[str(self.home / "fresh")]
        self.assertFalse(entry["claude"], "a missing launcher must not be recorded as done")
        self.assertGreaterEqual(len(self.looked), 1)
        self.assertNotIn("t_claude", self.cfg, "the path is never cached in the config")


class SelfUpdateTests(unittest.TestCase):
    """A box's installer replaces the file; the running watcher must pick it up without anyone restarting it."""

    def test_the_watcher_runs_new_code_in_the_same_process_when_its_file_is_replaced(self):
        import time as _time
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        copy = tmp / "agent-session-sync.py"
        shutil.copy(ROOT / "scripts" / "agent-session-sync.py", copy)
        home = tmp / "home"
        home.mkdir()
        log = tmp / "log"
        with open(log, "w") as fh:
            proc = subprocess.Popen(["python3", str(copy), "--home", str(home), "--interval", "0.2",
                                     "--state-dir", str(tmp / "state"), "--codex-seed", "/nonexistent"], stdout=fh, stderr=fh)
        self.addCleanup(proc.kill)
        _time.sleep(1.0)
        new = copy.read_text() + "\n# a newer version\n"
        tmp_new = tmp / "new"
        tmp_new.write_text(new)
        os.replace(tmp_new, copy)                         # atomic, like the installer
        deadline = _time.time() + 10
        while _time.time() < deadline and "my code changed" not in log.read_text():
            _time.sleep(0.2)
        self.assertIn("my code changed", log.read_text())
        _time.sleep(1.0)
        self.assertIsNone(proc.poll(), "the process is still running: it re-executed, it did not exit")
        self.assertGreaterEqual(log.read_text().count("watching "), 2, "the new code started watching again")


class UpdateWiringTests(unittest.TestCase):
    def read(self, name):
        return (ROOT / name).read_text()

    def test_the_ssm_step_replaces_files_atomically_and_only_when_they_differ(self):
        sh = self.read("scripts/ssm-agent-session-sync.sh")
        self.assertIn('cmp -s "\\$1" "\\$2"', sh)
        self.assertIn('install -m "\\$3" "\\$1" "\\$2.new" && mv -f "\\$2.new" "\\$2"', sh)
        self.assertNotIn("> /usr/local/bin/agent-session-sync", sh, "never write the live script in place")

    def test_rendered_ssm_parameters_fit_and_extract_the_checked_in_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            capture = tmp / "parameters.json"
            aws = tmp / "aws"
            aws.write_text("""#!/bin/sh
case "$2" in
    describe-instance-information) echo Online ;;
    send-command)
        while [ "$1" != --parameters ]; do shift; done
        printf %s "$2" > "$CAPTURE"
        exit 31 ;;
    *) exit 32 ;;
esac
""")
            aws.chmod(0o755)
            result = subprocess.run(["bash", ROOT / "scripts/ssm-agent-session-sync.sh", "test-instance", "us-west-1"],
                                    env=dict(os.environ, PATH=f"{tmp}:/usr/bin:/bin", CAPTURE=str(capture),
                                             ASS_ARGS="--owner ejc3 --repo dolphin-labs-hq/dolphin-labs --require-clone-marker"),
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 31, result.stderr)
            # Leave headroom in the 64 KiB document for AWS-RunShellScript and its wrapper.
            self.assertLess(capture.stat().st_size, 60_000)
            command, = json.loads(capture.read_text())["commands"]
            unpack, separator, _ = command.partition("printf '[Service]")
            self.assertTrue(separator)
            subprocess.run(["sh", "-ec", unpack + 'cp "$t/"* "$OUT/"'], check=True,
                           env=dict(os.environ, OUT=str(tmp)), capture_output=True, timeout=10)
            for name, source in {"script": "agent-session-sync.py", "active": "agent-active-dirs.py",
                                 "seeder": "codex-seed-thread.py", "unit": "agent-session-sync@.service"}.items():
                with self.subTest(name=name):
                    self.assertEqual((tmp / name).read_bytes(), (ROOT / "scripts" / source).read_bytes())

    def test_the_jumpboxes_get_the_codex_seeder_the_watcher_calls(self):
        sh = self.read("scripts/ssm-agent-session-sync.sh")
        self.assertIn('seeder=$(encode "$here/codex-seed-thread.py")', sh)
        self.assertIn('put "\\$t/seeder" /usr/local/bin/codex-seed-thread 755 || true', sh)
        self.assertNotRegex(sh, r'seeder" /usr/local/bin/codex-seed-thread 755 && restart=1')
        self.assertIn("codex-seed-thread.py", self.read("agent-session-sync.tf"), "a changed seeder re-runs the step")
        self.assertIn("${local.codex_seed_thread_install}", self.read("jumpbox2-user-data.tf"))
        self.assertIn("/usr/local/bin/codex-seed-thread", self.read("codex-remote-control.tf"))
        default = (ROOT / "scripts" / "agent-session-sync.py").read_text()
        self.assertIn('"--codex-seed", default="/usr/local/bin/codex-seed-thread"', default, "the path the installers write")

    def test_the_box_installers_replace_the_script_atomically_too(self):
        tf = self.read("agent-session-sync.tf")
        self.assertIn("cat > /usr/local/bin/agent-session-sync.new <<'AGENTSYNC'", tf)
        self.assertIn("mv -f /usr/local/bin/agent-session-sync.new /usr/local/bin/agent-session-sync", tf)
        self.assertNotIn("cat > /usr/local/bin/agent-session-sync <<", tf, "never write the live script in place")

    def test_a_running_watcher_is_restarted_only_when_its_unit_or_policy_changed(self):
        sh = self.read("scripts/ssm-agent-session-sync.sh")
        self.assertIn('put "\\$t/unit" /etc/systemd/system/agent-session-sync@.service 644 && restart=1', sh)
        self.assertIn('systemctl stop agent-session-sync@ubuntu.service', sh)
        self.assertLess(sh.index('systemctl stop agent-session-sync@ubuntu.service'),
                        sh.index('put "\\$t/script" /usr/local/bin/agent-session-sync 755'))
        self.assertNotRegex(sh, r'script"? /usr/local/bin/agent-session-sync 755 && restart=1')
        self.assertIn('[ "\\$restart" = 1 ] && systemctl restart agent-session-sync@ubuntu.service', sh)

    def test_put_replaces_atomically_reports_a_change_and_leaves_an_identical_file_alone(self):
        sh = self.read("scripts/ssm-agent-session-sync.sh")
        line = next(l for l in sh.splitlines() if l.startswith("put() {"))
        func = line.replace("\\$", "$")
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "src").write_text("new")
        run = lambda: subprocess.run(["bash", "-c", func + '; put "%s" "%s" 644' % (tmp / "src", tmp / "dst")]).returncode
        self.assertEqual(run(), 0)                         # installed: success means "changed"
        self.assertEqual((tmp / "dst").read_text(), "new")
        mtime = (tmp / "dst").stat().st_mtime_ns
        self.assertEqual(run(), 1)                         # identical: nothing done
        self.assertEqual((tmp / "dst").stat().st_mtime_ns, mtime)
        self.assertFalse((tmp / "dst.new").exists())

    def test_the_watcher_on_nextjs_does_not_depend_on_a_codex_login(self):
        tf = self.read("nextjs-user-data.tf")
        block = tf[tf.index("cat > /usr/local/bin/agents-enable"):tf.index("AGENTSENABLE\nchmod 755")]
        codex_guard = block.index('if [ -s "/home/$u/.codex/auth.json" ]; then')
        end_of_codex = block.index("\n  fi\n", codex_guard)
        watch = block.index('systemctl enable "agent-session-sync@$u.service"')
        self.assertGreater(watch, end_of_codex, "the watcher is enabled after the Codex block closes, not inside it")
        guard = block[block.rindex("if [", 0, watch):watch]
        self.assertIn('/home/$u/.claude/.credentials.json', guard)
        self.assertIn('/home/$u/.codex/auth.json', guard)
        self.assertIn("||", guard, "either login is enough")


class AdminInstallOrderingTests(unittest.TestCase):
    """Both admin paths fence the old watcher before publishing the new dev-default script."""

    def run_install(self, kind, stop_ok=True, unchanged=False, policy_write_ok=True, enable_write_ok=True):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        bin_, programs, units = d / "bin", d / "programs", d / "units"
        for p in (bin_, programs, units):
            p.mkdir()
        policy = units / "agent-session-sync@ubuntu.service.d" / "policy.conf"
        policy.parent.mkdir()
        args = "--owner ejc3 --repo dolphin-labs-hq/dolphin-labs --require-clone-marker"
        old_args = args if unchanged else "--owner ejc3 --repo dolphin-labs-hq/dolphin-labs"
        policy.write_text('[Service]\nEnvironment="ASS_ARGS=%s"\n' % old_args)
        (programs / "agent-session-sync").write_text("old script\n")
        (units / "agent-session-sync@.service").write_text("unit\n")
        active, log = d / "active", d / "log"
        active.touch()

        def fake(name, body):
            p = bin_ / name
            p.write_text("#!/bin/bash\n" + body)
            p.chmod(0o755)

        fake("systemctl", f'''case "$1" in
show) echo loaded ;;
stop) echo stop >> {log}; {'rm -f ' + str(active) if stop_ok else 'exit 1'} ;;
start|restart) echo "$1" >> {log}; touch {active} ;;
is-active) test -e {active} ;;
*) exit 0 ;;
esac
''')
        fake("mv", 'echo "publish ${@: -1}" >> "$ORDER_LOG"\nexec /usr/bin/mv "$@"\n')
        fake("sleep", "exit 0\n")
        fake("journalctl", "exit 0\n")
        if not enable_write_ok:
            fake("cat", "printf '[Service]\\n'; exit 1\n")
        tf = (ROOT / "agent-session-sync.tf").read_text()
        if kind == "ssm":
            sh = (ROOT / "scripts/ssm-agent-session-sync.sh").read_text()
            body = sh.split("read -r -d '' remote <<REMOTE || true\n", 1)[1].split("\nREMOTE\n", 1)[0].replace("\\$", "$")
            for key, data in (("script", b"new script\n"), ("seeder", b"seeder\n"), ("active", b"active\n"), ("unit", b"unit\n")):
                body = body.replace("$" + key, base64.b64encode(gzip.compress(data, mtime=0)).decode())
            body = body.replace("$ASS_ARGS", args)
        else:
            prepare = tf.split("agent_session_sync_prepare_admin = <<-PREPARE\n", 1)[1].split("\nPREPARE\n", 1)[0]
            enable = tf.split("agent_session_sync_enable_ubuntu = <<-ENABLE\n", 1)[1].split("\nENABLE\n", 1)[0]
            body = prepare.replace("${local.agent_session_sync_admin_args}", args)
            body += '\nprintf "new script\\n" > /usr/local/bin/agent-session-sync\necho "publish /usr/local/bin/agent-session-sync" >> "$ORDER_LOG"\n'
            body += enable.replace("${local.agent_session_sync_ubuntu_args}", args)
        body = body.replace("/usr/local/bin", str(programs)).replace("/etc/systemd/system", str(units))
        if not policy_write_ok:
            body = "printf() { builtin printf '[Service]\\n'; return 1; }\n" + body
        self.assertNotIn("/usr/local/bin", body)
        self.assertNotIn("/etc/systemd/system", body)
        result = subprocess.run(["bash", "-c", body], capture_output=True, text=True, timeout=10,
                                env={"PATH": str(bin_) + ":/usr/bin:/bin", "ORDER_LOG": str(log)})
        operations = log.read_text().splitlines() if log.exists() else []
        return result, operations, programs, policy

    def test_admin_paths_stop_then_publish_policy_and_script_then_start(self):
        for kind in ("ssm", "bootstrap"):
            with self.subTest(kind=kind):
                result, operations, programs, policy = self.run_install(kind)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertLess(operations.index("stop"), operations.index("publish " + str(policy)))
                self.assertLess(operations.index("publish " + str(policy)), operations.index("publish " + str(programs / "agent-session-sync")))
                self.assertLess(operations.index("publish " + str(programs / "agent-session-sync")), operations.index("start"))

    def test_a_failed_stop_aborts_both_admin_paths_before_publication(self):
        for kind in ("ssm", "bootstrap"):
            with self.subTest(kind=kind):
                result, operations, programs, policy = self.run_install(kind, stop_ok=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(operations, ["stop"])
                self.assertEqual((programs / "agent-session-sync").read_text(), "old script\n")
                self.assertNotIn("--require-clone-marker", policy.read_text())

    def test_an_unchanged_admin_policy_does_not_restart_the_watcher(self):
        for kind in ("ssm", "bootstrap"):
            with self.subTest(kind=kind):
                result, operations, _, _ = self.run_install(kind, unchanged=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(set(operations) & {"stop", "start", "restart"})

    def test_a_partial_policy_write_aborts_before_policy_or_script_publication(self):
        for kind in ("ssm", "bootstrap"):
            with self.subTest(kind=kind):
                result, operations, programs, policy = self.run_install(kind, policy_write_ok=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(operations, [])
                self.assertEqual((programs / "agent-session-sync").read_text(), "old script\n")
                self.assertNotIn("--require-clone-marker", policy.read_text())

    def test_a_failed_bootstrap_enable_write_keeps_the_strict_policy_and_watcher_stopped(self):
        result, operations, _, policy = self.run_install("bootstrap", enable_write_ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("start", operations)
        self.assertNotIn("restart", operations)
        self.assertIn("--require-clone-marker", policy.read_text())


class CodexSeedTests(Base):
    """A seed turn takes minutes and its child can fail: starting it is not success, its exit status is."""

    def setUp(self):
        super().setUp()
        bindir = self.home / ".local" / "bin"
        bindir.mkdir(parents=True)
        (bindir / "codex").write_text("#!/bin/sh\nexit 0\n")        # `codex login status`: logged in
        (bindir / "codex").chmod(0o755)
        self.counter = Path(self.tmp) / "attempts"
        self.seed = Path(self.tmp) / "seed"
        self.seed.write_text('#!/bin/sh\necho x >> %s\n[ "$(wc -l < %s)" -ge 2 ]\n' % (self.counter, self.counter))
        self.seed.chmod(0o755)                                            # fails the first time, succeeds the second
        self.cfg.update({"codex_seed": str(self.seed), "state_dir": str(Path(self.tmp) / "state")})
        self.launcher = ass.Launcher(self.cfg)

    def wait_for(self, path, want):
        import time as _time
        deadline = _time.time() + 10
        while _time.time() < deadline:
            got = self.launcher.start_codex(path)
            if got is not None:
                return got
            _time.sleep(0.05)
        self.fail("the seed never finished")

    def test_starting_the_seed_is_not_success_and_a_failed_child_is_retried(self):
        self.assertIsNone(self.launcher.start_codex("/r"), "just started: not done, not failed")
        self.assertFalse(self.wait_for("/r", False), "the child exited nonzero: a failure, to be retried")
        self.assertIsNone(self.launcher.start_codex("/r"), "a retry starts a new child")
        self.assertTrue(self.wait_for("/r", True), "exit 0 is the only success")
        self.assertEqual(len(self.counter.read_text().split()), 2)

    def test_the_scan_marks_codex_done_only_when_the_child_succeeded_and_polls_while_it_runs(self):
        self.scan()
        r = make_repo(self.home, "fresh")
        self.launcher = FakeLauncher()
        results = iter([None, None, False, None, True])
        self.launcher.start = lambda kind, path: True if kind == "claude" else next(results)
        self.scan(now=1005)
        self.assertFalse(self.state.known[str(r)]["codex"], "running: not done")
        self.scan(now=1006)                                                # polled again at once, not after 60 s
        self.scan(now=1007)                                                # the child failed
        self.assertFalse(self.state.known[str(r)]["codex"])
        self.scan(now=1008)                                                # a failure waits RETRY_SECONDS
        self.assertFalse(self.state.known[str(r)]["codex"])
        self.scan(now=1007 + ass.RETRY_SECONDS + 1)                        # retried: started again
        self.scan(now=1007 + ass.RETRY_SECONDS + 2)                        # and succeeded
        self.assertTrue(self.state.known[str(r)]["codex"])


    def test_a_missing_seeder_is_a_retry_never_a_silent_success(self):
        self.cfg["codex_seed"] = str(Path(self.tmp) / "not-installed")
        self.assertFalse(self.launcher.start_codex("/r"))
        self.cfg["codex_seed"] = None
        self.assertFalse(self.launcher.start_codex("/r"))

    def test_the_scan_leaves_codex_unfinished_while_the_seeder_is_missing_and_finishes_it_when_it_appears(self):
        self.cfg["codex_seed"] = str(Path(self.tmp) / "later")
        self.cfg["t_claude_arg"] = "auto"
        self.launcher = ass.Launcher(self.cfg)
        self.launcher.start_claude = lambda path: True
        self.scan()
        r = make_repo(self.home, "fresh")
        self.scan(now=1005)
        self.assertFalse(self.state.known[str(r)]["codex"])
        later = Path(self.tmp) / "later"
        later.write_text("#!/bin/sh\nexit 0\n")
        later.chmod(0o755)
        self.scan(now=1005 + ass.RETRY_SECONDS + 1)
        for tick in range(100):                                            # the child runs, then is polled
            self.scan(now=1100 + tick)
            if self.state.known[str(r)]["codex"]:
                break
            import time as _time
            _time.sleep(0.05)
        self.assertTrue(self.state.known[str(r)]["codex"])


class OwnerRefreshTests(Base):
    """gh login or the owners file changes while the watcher runs."""

    def setUp(self):
        super().setUp()
        self.cfg.update({"owners_extra": [], "owners": ass.allowed_owners(str(self.home), []),
                         "owners_sig": ass.owners_signature(str(self.home))})

    def login(self, user):
        (self.home / ".config" / "gh").mkdir(parents=True, exist_ok=True)
        (self.home / ".config" / "gh" / "hosts.yml").write_text("github.com:\n    user: %s\n" % user)

    def test_logging_in_to_gh_after_the_watcher_started_makes_later_clones_count(self):
        self.scan()
        self.login("acme")
        self.scan(now=1005)                                                # picks the owner up
        r = make_repo(self.home, "later", origin="https://github.com/acme/later")
        self.scan(now=1010)
        self.assertEqual(self.started(), [str(r)])

    def test_an_edit_of_the_owners_file_is_picked_up_too(self):
        self.scan()
        (self.home / ".config" / "agent-session-sync").mkdir(parents=True)
        (self.home / ".config" / "agent-session-sync" / "owners").write_text("acme\n")
        self.scan(now=1005)
        r = make_repo(self.home, "later", origin="https://github.com/acme/later")
        self.scan(now=1010)
        self.assertEqual(self.started(), [str(r)])

    def test_a_clone_from_before_the_owner_was_allowed_is_launched_when_it_is_allowed_if_it_came_after_the_first_run(self):
        self.scan()
        r = make_repo(self.home, "early", origin="https://github.com/acme/early")
        self.scan(now=1005)
        self.assertEqual(self.started(), [], "not this account's yet")
        self.login("acme")
        self.scan(now=1010)
        self.assertEqual(self.started(), [str(r)])

    def test_adding_an_owner_never_launches_the_old_clones_that_were_there_at_the_first_run(self):
        old = [make_repo(self.home, "old%d" % i, origin="https://github.com/acme/old%d" % i) for i in range(3)]
        self.scan()                                                        # the first run: recorded, ignored
        self.login("acme")
        self.scan(now=1005)
        self.scan(now=1010)
        self.assertEqual(self.started(), [], "an old clone the boot launcher skipped stays skipped: %s" % old)

    def test_nothing_is_reread_when_nothing_changed(self):
        self.scan()
        calls = []
        real = ass.allowed_owners
        ass.allowed_owners = lambda *a: calls.append(a) or real(*a)
        self.addCleanup(setattr, ass, "allowed_owners", real)
        for tick in range(5):
            self.scan(now=1005 + tick)
        self.assertEqual(calls, [])


class ReplacementCloneTests(Base):
    """The same pathname is not the same checkout."""

    def setUp(self):
        super().setUp()
        self.scan()
        self.repo = make_repo(self.home, "fresh")
        self.scan(now=1005)
        self.launcher.calls.clear()

    def test_a_checkout_whose_identity_changed_at_the_same_path_is_new(self):
        entry = self.state.known[str(self.repo)]
        self.assertIsNotNone(entry.get("id"), "the identity is recorded when the repo is first seen")
        entry["id"] = [entry["id"][0], entry["id"][1] + 7]                # what a replacement clone would look like
        self.scan(now=1010)
        self.assertEqual(sorted(self.launcher.calls), [("claude", str(self.repo)), ("codex", str(self.repo))])

    def test_a_filesystem_uuid_survives_renumbering_but_distinguishes_disks_with_matching_inodes(self):
        repo = str(self.repo)
        self.state.known[repo].pop("fs_uuid", None)
        with mock.patch.object(ass, "filesystem_uuid", return_value="disk-A"):
            self.scan(now=1010)
            self.assertEqual(self.launcher.calls, [])
            entry = self.state.known[repo]
            self.assertEqual(entry["fs_uuid"], "disk-A")
            entry["id"][0] += 1
            self.state.save()
            state = ass.State(self.state.path, boot_id="next-boot")
            self.scan(now=2000, state=state)
            self.assertEqual(self.launcher.calls, [])
        with mock.patch.object(ass, "filesystem_uuid", return_value="disk-B"):
            self.scan(now=2100, state=state)
        self.assertEqual(sorted(self.launcher.calls), [("claude", repo), ("codex", repo)])

    def test_temporary_uuid_lookup_failure_preserves_the_last_verified_uuid(self):
        entry = self.state.known[str(self.repo)]
        entry["fs_uuid"] = "disk-A"
        with mock.patch.object(ass, "filesystem_uuid", return_value=None):
            self.scan(now=1010)
        self.assertEqual(self.launcher.calls, [])
        self.assertEqual(ass.State(self.state.path).known[str(self.repo)]["fs_uuid"], "disk-A")

    def test_missing_uuid_still_detects_a_different_device_on_the_same_boot(self):
        entry = self.state.known[str(self.repo)]
        entry.pop("fs_uuid", None)
        entry["id"][0] += 1
        self.state.save()
        with mock.patch.object(ass, "filesystem_uuid", return_value=None):
            self.scan(now=1010, state=ass.State(self.state.path, boot_id=self.state.boot_id))
        self.assertEqual(sorted(self.launcher.calls), [("claude", str(self.repo)), ("codex", str(self.repo))])

    def test_ordinary_git_activity_does_not_make_a_checkout_new(self):
        for n in range(3):
            (self.repo / "f").write_text("change %d" % n)
            git(self.repo, "commit", "-q", "-am", "c%d" % n)
            git(self.repo, "checkout", "-q", "-b", "b%d" % n)
            git(self.repo, "config", "user.name", "x%d" % n)
            self.scan(now=1010 + n)
        self.assertEqual(self.launcher.calls, [], "HEAD and config are replaced by git all the time; .git itself is not")

    def test_state_from_an_older_version_gets_an_identity_without_relaunching(self):
        self.state.known[str(self.repo)].pop("id")
        self.scan(now=1010)
        self.assertEqual(self.launcher.calls, [])
        self.assertIsNotNone(self.state.known[str(self.repo)]["id"])


class TmuxTmpdirTests(unittest.TestCase):
    def test_resolve_prefers_private_dir_and_falls_back_only_to_live_legacy_socket(self):
        import socket as sockmod
        with tempfile.TemporaryDirectory(prefix="test-ass-tmux.") as td:
            home = Path(td) / "home"
            legacy_tmp = Path(td) / "tmp"
            home.mkdir()
            legacy_tmp.mkdir()
            uid = os.getuid()
            fake_tmux = Path(td) / "fake-tmux"
            fake_tmux.write_text('#!/bin/sh\n[ "$1" = list-sessions ] && [ "$TMUX_TMPDIR" = "' + str(legacy_tmp) + '" ] && exit 0\nexit 1\n')
            fake_tmux.chmod(0o755)

            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("TMUX_TMPDIR", None)
                # No legacy socket: uses private dir with 0700.
                priv = ass.resolve_tmux_tmpdir(str(home), tmux_bin=str(fake_tmux), fallback_tmp=str(legacy_tmp))
                self.assertEqual(priv, str(home / ".local/state/tmux"))
                self.assertEqual(os.stat(priv).st_mode & 0o777, 0o700)

                # Live legacy socket and no private socket: falls back to legacy_tmp.
                leg_dir = legacy_tmp / f"tmux-{uid}"
                leg_dir.mkdir(mode=0o700)
                s = sockmod.socket(sockmod.AF_UNIX, sockmod.SOCK_STREAM)
                try:
                    s.bind(str(leg_dir / "default"))
                    got = ass.resolve_tmux_tmpdir(str(home), tmux_bin=str(fake_tmux), fallback_tmp=str(legacy_tmp))
                    self.assertEqual(got, str(legacy_tmp))

                    # Once a private socket exists, prefers private dir even if legacy socket remains.
                    priv_dir = Path(priv) / f"tmux-{uid}"
                    priv_dir.mkdir(mode=0o700)
                    s2 = sockmod.socket(sockmod.AF_UNIX, sockmod.SOCK_STREAM)
                    try:
                        s2.bind(str(priv_dir / "default"))
                        got2 = ass.resolve_tmux_tmpdir(str(home), tmux_bin=str(fake_tmux), fallback_tmp=str(legacy_tmp))
                        self.assertEqual(got2, str(home / ".local/state/tmux"))
                    finally:
                        s2.close()
                finally:
                    s.close()

            # Explicit TMUX_TMPDIR in env always wins.
            with mock.patch.dict(os.environ, {"TMUX_TMPDIR": "/custom/tmux"}):
                self.assertEqual(ass.resolve_tmux_tmpdir(str(home)), "/custom/tmux")


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
