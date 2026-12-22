#!/usr/bin/env python3
"""Exercise the cleanup worker against real isolated Git repositories."""
import contextlib
import email.utils
import errno
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from unittest import mock


SOURCE = Path(os.environ.get("PRUNE_WORKER", Path(__file__).with_name("nextjs-worktree-retire.py")))
SPEC = importlib.util.spec_from_file_location("nextjs_worktree_retire", SOURCE)
WORKER = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = WORKER
SPEC.loader.exec_module(WORKER)
GIT = "/usr/bin/git"
DAY = 86400


class Fixture(unittest.TestCase):
    """A home with one clone, a bare "GitHub", a made-up /proc, and a clock thirty days on."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.home = self.base / "home"
        self.home.mkdir()
        self.repo = self.home / "app"
        self.remote = self.base / "origin"
        self.proc = self.base / "proc"
        (self.proc / "self/ns").mkdir(parents=True)
        (self.proc / "self/ns/mnt").symlink_to("mnt:[1]")
        self.mountinfo = self.proc / "self/mountinfo"
        self.mountinfo.write_text(f"1 1 8:1 /homes/me {self.home} rw - ext4 /dev/test rw\n")
        self.ndev = self.base / "ndev"
        self.ndev.mkdir()
        self.uid = os.geteuid()
        self.device = self.home.stat().st_dev
        self.environment = {"HOME": str(self.home), "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8",
                            "GIT_ALLOW_PROTOCOL": "file", "GIT_CONFIG_NOSYSTEM": "1"}
        self.git(self.home, "init", "-q", "-b", "main", str(self.repo))
        self.git(self.home, "init", "-q", "--bare", "-b", "main", str(self.remote))
        self.git(self.repo, "config", "user.name", "Fixture")
        self.git(self.repo, "config", "user.email", "fixture@example.com")
        (self.repo / "src").mkdir()
        (self.repo / "src/code").write_text("base\n")
        (self.repo / ".gitignore").write_text("*.local\n.scratch/\nnode_modules/\n/.next\ntarget\n")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-qm", "base")
        self.git(self.repo, "remote", "add", "origin", str(self.remote))
        self.push()
        self.origin_url = b"https://github.com/example/app.git\n"
        self.pulls = []  # open pull requests: (branch, sha)
        self.crontab = b"no crontab for me\n@failed\n"
        self.containing = []  # states of the pull requests GitHub says contain a commit
        self.fork = b"false\n"
        self.folders = []  # where a person has a session
        self.date = lambda: time.time()
        self.asked = 0
        self.later = time.time() + 30 * DAY
        self.archives = self.home / ".local/share/worktree-archive"
        real_run, real_quiet_since = WORKER.run, WORKER.quiet_since
        # Watched, and quiet, for ever; the tests of the watch itself say otherwise.
        self.watched = True

        def fixture_quiet_since(*args):
            return 0 if self.watched else real_quiet_since(*args)

        def fixture_run(home, argv, timeout=WORKER.TIMEOUT, **options):
            if argv[0] == GIT and "get-url" in argv:
                return self.origin_url
            if WORKER.CRONTAB in argv:
                return self.crontab
            if argv[0] == WORKER.ACTIVE_DIRS:
                return "".join(f"{folder}\n" for folder in self.folders).encode()
            if argv[-1] == "rate_limit":
                return f"Date: {email.utils.formatdate(self.date(), usegmt=True)}\r\n".encode()
            if "ls-remote" in argv:
                self.asked += 1
                self.assertIn("https://github.com/example/app.git", argv)
                argv = [str(self.remote) if a.startswith("https:") else a for a in argv]
                options["env"] = {**options["env"], "GIT_ALLOW_PROTOCOL": "file"}
            if argv[-1] == ".fork":
                return self.fork
            if argv[-1] == ".[].state":
                return "".join(f"{state}\n" for state in self.containing).encode()
            if argv[0] == "/usr/bin/gh":
                self.assertEqual(argv[-1], "repos/example/app/pulls?state=open&per_page=100&page=1")
                body = [{"head": {"ref": ref, "sha": sha}} for ref, sha in self.pulls]
                return (f"HTTP/2.0 200 OK\r\nDate: {email.utils.formatdate(self.date(), usegmt=True)}\r\n\r\n"
                        + json.dumps(body)).encode()
            return real_run(home, argv, timeout, **options)

        for name, value in (("PROC", self.proc), ("PUBLISHED", self.ndev), ("CRONTAB", "/bin/true"), ("ACTIVE_DIRS", "/bin/echo"),
                            ("pressure", lambda home: True), ("run", fixture_run), ("quiet_since", fixture_quiet_since), ("wall", lambda: self.later)):
            patch = mock.patch.object(WORKER, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def git(self, repo, *args):
        return subprocess.run([GIT, "-C", str(repo), *args], env=self.environment,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=20).stdout

    def push(self):
        self.git(self.repo, "push", "-q", "origin", "main")

    def worktree(self, name, *where):
        path = self.home.joinpath(*where, name)
        self.git(self.repo, "worktree", "add", "-q", "-b", name.strip("."), str(path), "main")
        return path

    def commit(self, path, text=None):
        # Distinct content, so two worktrees never share one commit object.
        (path / "src/code").write_text(text or f"feature {path.name}\n")
        self.git(path, "commit", "-qam", path.name)
        return self.head(path)

    def head(self, path):
        return self.git(path, "rev-parse", "HEAD").decode().strip()

    def finished(self, name, *where):
        """A worktree with a pushed commit, notes and build output, and nothing left to do."""
        path = self.worktree(name, *where)
        self.commit(path)
        self.git(path, "push", "-q", "origin", name.strip("."))
        (path / ".scratch").mkdir()
        (path / ".scratch/notes.md").write_text("keep me\n")
        self.output(path, "node_modules/pkg")
        return path

    def output(self, path, *relative):
        """Build output as its tool leaves it, with the file that proves whose it is."""
        for name in relative:
            (path / name).mkdir(parents=True, exist_ok=True)
            own = {"node_modules": ".package-lock.json", ".next": "trace", "target": ".rustc_info.json"}
            (path / name / own.get(Path(name).name, "artifact.bin")).write_bytes(b"x" * 65536)
            (path / name / own.get(Path(name).name, "artifact.bin")).chmod(0o755)  # as a program is
            for depth, part in enumerate(Path(name).parts):
                if part in WORKER.BUILD_NAMES:
                    sign = {"node_modules": ".modules.yaml", ".next": "BUILD_ID", "target": "CACHEDIR.TAG"}[part]
                    (path / Path(*Path(name).parts[:depth + 1]) / sign).touch()
                    # What sits directly in it is the tool's own too: a package, a Cargo profile.
                    below = path / Path(*Path(name).parts[:depth + 2])
                    if part != ".next" and depth + 1 < len(Path(name).parts):
                        (below / {"node_modules": "package.json", "target": ".cargo-lock"}[part]).touch()

    def admin(self, path):
        return Path(self.git(path, "rev-parse", "--absolute-git-dir").decode().strip())

    def process(self, pid="2147483647", namespace="mnt:[1]", **links):
        proc = self.proc / pid
        (proc / "fd").mkdir(parents=True)
        (proc / "ns").mkdir()
        (proc / "ns/mnt").symlink_to(namespace)
        (proc / "status").write_text(f"Uid:\t{self.uid}\t{self.uid}\t{self.uid}\t{self.uid}\n")
        for name, target in links.items():
            (proc / {"fd": "fd/3"}.get(name, name)).symlink_to(target)
        return proc

    def session(self, record, name=".claude/projects/x/s.jsonl", when=None):
        """Append a record written `when` (default: the worker's now, less a minute)."""
        when = self.later - 60 if when is None else when
        file = self.home / name
        file.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))
        with file.open("a") as out:
            out.write(json.dumps({"timestamp": stamp, **record}) + "\n")
        os.utime(file, (when, when))

    def listing(self):
        return WORKER.listing(self.home, self.uid)

    def list(self):
        return self.listing()["candidates"]

    def remove(self, token):
        return WORKER.retire(self.home, self.uid, token)

    def tidy(self, days=0):
        """What the next run does first, `days` later."""
        self.later += days * DAY
        if not self.watched:
            with contextlib.suppress(WORKER.Incomplete):
                WORKER.watch(self.home, self.uid)
        done = WORKER.tidy(self.home, self.uid)
        return {key: n for key, n in done.items() if n}

    def gone(self, path):
        """Retire it, let its time pass, delete it."""
        [candidate] = self.list()
        self.assertEqual(self.remove(candidate["token"]), {"status": "held"})
        self.assertFalse(path.exists())
        self.assertEqual(self.tidy(4), {"finished": 1})
        self.assertEqual(self.held(), [])

    def archived(self):
        return sorted(self.archives.glob("*/*.tar.gz"))

    def journal(self):
        file = self.archives / "removals.jsonl"
        return [json.loads(line) for line in file.read_text().split("\n") if line] if file.exists() else []

    def held(self):
        folder = self.archives / ".removing"
        return sorted(os.listdir(folder)) if folder.exists() else []

    def members(self, archive):
        with tarfile.open(archive, "r:gz") as tar:
            return {m.name: (tar.extractfile(m).read() if m.isfile() else m.type) for m in tar}

    def restore(self, *args):
        return subprocess.run([str(self.archives / "restore"), *map(str, args)], env=self.environment,
                              capture_output=True, text=True, timeout=30)


# One row per condition: a change to a finished worktree that must keep it, and the reason reported.
# Each is made at four moments: before the listing, after it, once the worktree has been archived
# and renamed, and while it is held, before it would be deleted.
CONDITIONS = {}


def condition(*reasons):
    def add(change):
        CONDITIONS[change.__name__] = (change, reasons)
        return change
    return add


@condition("unpushed", "identity")
def an_unpushed_commit(t, path):
    t.commit(path, "newer\n")


@condition("unpushed")
def a_branch_deleted_on_github(t, path):
    t.git(t.remote, "update-ref", "-d", "refs/heads/" + t.name)


@condition("open-pr")
def an_open_pull_request_by_branch(t, path):
    t.pulls.append((t.name, "0" * 40))


@condition("open-pr")
def an_open_pull_request_that_has_its_commit(t, path):
    # The queue's or a stack's upper layer: another branch, whose head descends from this commit.
    upper = t.home / "upper"
    t.git(t.repo, "worktree", "add", "-q", "--detach", str(upper), t.commit_id)
    t.pulls.append(("upper", t.commit(upper, "upper\n")))


@condition("dirty")
def an_edited_file(t, path):
    (path / "src/code").write_text("edited\n")


@condition("dirty")
def an_untracked_file(t, path):
    (path / "draft.txt").write_text("draft\n")


@condition("dirty")
def a_staged_change(t, path):
    (path / "src/code").write_text("staged\n")
    t.git(path, "add", "src/code")


@condition("dirty")
def an_edit_git_status_hides(t, path):
    t.git(path, "update-index", "--assume-unchanged", "src/code")
    (path / "src/code").write_text("hidden\n")


@condition("stashed")
def a_stash(t, path):
    (path / "src/code").write_text("stashed\n")
    t.git(path, "stash")


@condition("operation")
def an_unfinished_merge(t, path):
    (t.admin(path) / "MERGE_HEAD").write_text(t.commit_id + "\n")


@condition("operation")
def a_git_lock(t, path):
    (t.admin(path) / "index.lock").touch()


@condition("operation")
def a_private_ref(t, path):
    t.git(path, "update-ref", "refs/worktree/mine", "HEAD")


@condition("locked", "identity")
def a_worktree_lock(t, path):
    (t.admin(path) / "locked").write_text("somebody's reason\n")


@condition("repository")
def a_setting_of_its_own(t, path):
    t.git(t.repo, "config", "extensions.worktreeConfig", "true")
    t.git(path, "config", "--worktree", "user.email", "other@example.com")


@condition("marker")
def an_interactive_marker(t, path):
    marker = t.admin(path) / "claude-interactive"
    marker.touch()
    os.utime(marker, ns=(1, 1))  # of any age


@condition("busy")
def a_process_working_in_it(t, path):
    t.process(cwd=path / "src")


@condition("busy")
def a_process_with_a_file_open(t, path):
    t.process(fd=path / "src/code")


@condition("busy")
def a_process_running_from_it(t, path):
    t.process(exe=path / "node_modules/pkg/artifact.bin")


@condition("busy")
def a_process_mapping_a_file(t, path):
    (t.process() / "maps").write_text(
        f"7f0000000000-7f0000001000 r-xp 00000000 08:01 1    {path}/node_modules/a b.node (deleted)\n")


@condition("busy")
def a_process_given_its_path(t, path):
    (t.process() / "cmdline").write_bytes(b"watch\0--dir=" + os.fsencode(t.home / t.name) + b"\0")


@condition("busy")
def a_process_started_by_a_relative_path(t, path):
    (t.process(cwd=t.home) / "cmdline").write_bytes(b"python3\0" + os.fsencode(t.name) + b"/.scratch/serve.py\0")


@condition("busy")
def a_process_told_of_it_by_its_environment(t, path):
    (t.process() / "environ").write_bytes(b"HOME=/x\0DATA_DIR=" + os.fsencode(t.home / t.name) + b"/data\0")


@condition("busy")
def a_socket_in_it(t, path):
    (t.proc / "net").mkdir()
    (t.proc / "net/unix").write_text("Num       RefCount Protocol Flags    Type St Inode Path\n"
                                     f"0000: 00000002 00000000 00010000 0001 01 1 {path}/.scratch/s.sock\n")


@condition("busy")
def a_second_mount_of_it(t, path):
    with t.mountinfo.open("a") as stream:
        stream.write(f"3 1 8:1 /homes/me/{path.relative_to(t.home)} /mnt/x rw - ext4 /dev/test rw\n")


@condition("busy")
def a_process_in_a_second_mount_inside_the_home(t, path):
    with t.mountinfo.open("a") as stream:
        stream.write(f"3 1 8:1 /homes/me/{path.relative_to(t.home)} {t.home}/alias rw - ext4 /dev/test rw\n")
    t.process(cwd=t.home / "alias/src")


@condition("busy")
def a_container_that_mounts_it(t, path):
    proc = t.process(namespace="mnt:[2]", cwd="/")
    (proc / "mountinfo").write_text(f"9 1 0:9 / / rw - overlay overlay rw\n"
                                    f"10 9 8:1 /homes/me/{path.relative_to(t.home)} /work rw - ext4 /dev/test rw\n")


@condition("busy")
def a_sandbox_that_sees_home_elsewhere(t, path):
    proc = t.process(namespace="mnt:[3]", cwd=Path("/mnt/h") / path.relative_to(t.home) / "src")
    (proc / "mountinfo").write_text("9 1 0:9 / / rw - tmpfs tmpfs rw\n10 9 8:1 /homes/me /mnt/h rw - ext4 /dev/test rw\n")


@condition("busy")
def a_mount_inside_it(t, path):
    with t.mountinfo.open("a") as stream:
        stream.write(f"2 1 8:2 / {path}/src rw - ext4 /dev/other rw\n")


@condition("busy")
def a_published_site(t, path):
    (t.ndev / "web.env").write_text(f"DIR={path}/src\n")


@condition("busy")
def a_link_into_it_from_another_checkout(t, path):
    (t.repo / "src/a/b").mkdir(parents=True)
    (t.repo / "src/a/b/deps").symlink_to(path / "node_modules")


@condition("busy")
def a_link_into_it_from_the_home(t, path):
    (t.home / "current").symlink_to(path)


@condition("claimed")
def a_claude_command_naming_it(t, path):
    t.session({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "1", "name": "Bash", "input": {"command": f"cd ~/{t.name} && git log"}}]}},
        when=t.later + 1)


@condition("claimed")
def a_brief_naming_it_on_a_line_of_its_own(t, path):
    t.session({"type": "user", "message": {"content": f"Keep these two:\n{t.name}\nother"}}, when=t.later + 1)


@condition("claimed")
def an_answer_naming_it(t, path):
    t.session({"type": "user", "message": {"content": [{"type": "tool_result", "content": "answered"}]},
               "toolUseResult": {"answers": {"Which one stays?": f"\u201c{t.name}\u201d"}}}, when=t.later + 1)


@condition("claimed")
def a_shell_setting_naming_it(t, path):
    (t.home / ".zshrc").write_text(f"alias go='cd ~/{t.name}'\n")


@condition("claimed")
def a_script_naming_it(t, path):
    (t.home / ".local/bin").mkdir(parents=True, exist_ok=True)
    (t.home / ".local/bin/go").write_text(f"exec ~/{t.name}/run.sh\n")


@condition("claimed")
def a_codex_command_naming_it(t, path):
    t.session({"type": "response_item", "payload": {"type": "function_call", "arguments": f"cat {t.name}/x"}},
              ".codex/sessions/2026/r.jsonl", when=t.later + 1)


@condition("listed")
def a_conversation_database_naming_it(t, path):
    file = t.home / ".gemini/antigravity-cli/conversations/c.db"
    file.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(file)) as db:
        db.execute("create table steps (payload blob)")
        db.execute("insert into steps values (?)", (b"\x0a" + os.fsencode(t.home / t.name),))
        db.commit()
    os.utime(file, (t.later + 1, t.later + 1))


@condition("claimed")
def a_session_folder_in_it(t, path):
    t.folders.append(path)


@condition("claimed")
def a_cron_job_naming_it(t, path):
    t.crontab = f"0 * * * * $HOME/{t.name}/run.sh\n".encode()


@condition("claimed")
def a_service_naming_it(t, path):
    unit = t.home / ".config/systemd/user/x.service"
    unit.parent.mkdir(parents=True)
    unit.write_text(f"ExecStart=%h/{t.name}/run.sh\n")


@condition("touched", "archive")
def a_file_from_the_future_or_a_recent_write(t, path):
    # In the first two moments: written within the idle time. In the last: any write at all.
    note = path / ".scratch/notes.md"
    note.write_text("changed\n")
    os.utime(note, (t.later - DAY, t.later - DAY))


@condition("nested", "archive")
def a_repository_in_its_ignored_files(t, path):
    t.git(t.home, "init", "-q", str(path / ".scratch/clone"))


@condition("nested")
def a_bare_repository_in_its_ignored_files(t, path):
    t.git(t.home, "init", "-q", "--bare", str(path / ".scratch/store"))


@condition("nested", "archive")
def a_repository_in_its_build_output(t, path):
    t.git(t.home, "init", "-q", str(path / "node_modules/pkg"))


@condition("nested", "identity")
def another_worktree_inside_it(t, path):
    t.git(t.repo, "worktree", "add", "-q", "--detach", str(path / ".scratch/inner"), "main")


@condition("unknown", "archive", "dirty")
def a_folder_that_cannot_be_read(t, path):
    folder = path / "node_modules/pkg"
    folder.chmod(0)
    t.addCleanup(lambda: [f.chmod(0o755) for f in t.base.rglob("node_modules/pkg")])


@condition("remote")
def github_not_answering(t, path):
    shutil.rmtree(t.remote)


# test-nextjs-worktree-retire-mutations.py asks for only the conditions that should notice a missing check.
CONDITIONS = {name: row for name, row in CONDITIONS.items()
              if name in os.environ.get("PRUNE_CONDITIONS", "").split() or not os.environ.get("PRUNE_CONDITIONS")}


class ConditionTests(Fixture):
    """Every condition, at every moment it could stop holding."""

    def change(self, name, path):
        self.name = path_name = "candidate"
        assert path_name in str(path)
        self.commit_id = self.commit_id or self.head(path)
        CONDITIONS[name][0](self, path)

    def fresh(self):
        self.tearDown()
        self.doCleanups()
        self.setUp()
        self.commit_id = None
        return self.finished("candidate")

    def assert_whole(self, path, name, archives=0):
        self.assertTrue((path / ".git").is_file(), f"{name}: the worktree is where it was")
        self.assertTrue((path / ".scratch/notes.md").exists(), name)
        self.assertEqual(self.held(), [], name)
        self.assertEqual(len(self.archived()), archives, name)
        self.assertNotIn("removed", [row["outcome"] for row in self.journal()], name)
        if name != "a_folder_that_cannot_be_read":
            self.git(path, "status")  # Git knows it at its old place
        if name != "a_worktree_lock":
            self.assertNotIn(b"\nlocked", self.git(self.repo, "worktree", "list", "--porcelain"))

    @unittest.skipIf(os.geteuid() == 0, "root reads every folder")
    def test_unchanged_it_goes(self):
        path = self.fresh()
        self.gone(path)

    def test_a_change_before_the_listing_keeps_it(self):
        for name, (_, reasons) in CONDITIONS.items():
            with self.subTest(name):
                path = self.fresh()
                self.change(name, path)
                answer = self.listing()
                self.assertEqual(answer["candidates"], [])
                self.assertTrue(set(answer["kept"]) & set(reasons), answer["kept"])
                self.assertTrue(path.exists())

    def test_a_change_after_the_listing_keeps_it(self):
        for name, (_, reasons) in CONDITIONS.items():
            with self.subTest(name):
                path = self.fresh()
                [candidate] = self.list()
                self.change(name, path)
                answer = self.remove(candidate["token"])
                self.assertEqual(answer["status"], "skipped")
                self.assertIn(answer["reason"], (*reasons, "identity"))
                self.assert_whole(path, name)

    def test_a_change_once_it_is_moved_puts_it_back(self):
        for name, (_, reasons) in CONDITIONS.items():
            with self.subTest(name):
                path = self.fresh()
                [candidate] = self.list()
                real, seen = WORKER.recheck, []

                def last(scan, tree, state, *rest, real=real, seen=seen, name=name, path=path):
                    seen.append(state["held"])
                    self.assertFalse(path.exists(), "already out of reach")
                    self.assertEqual(len(self.archived()), 1, "already archived")
                    self.change(name, Path(state["held"]))
                    return real(scan, tree, state, *rest)

                with mock.patch.object(WORKER, "recheck", last):
                    answer = self.remove(candidate["token"])
                self.assertEqual(len(seen), 1)
                self.assertEqual(answer["status"], "skipped")
                self.assertIn(answer["reason"], (*reasons, "touched", "operation"))
                self.assert_whole(path, name)

    def test_a_change_while_it_is_held_puts_it_back(self):
        for name in CONDITIONS:
            with self.subTest(name):
                path = self.fresh()
                [candidate] = self.list()
                self.assertEqual(self.remove(candidate["token"]), {"status": "held"})
                self.assertEqual(self.tidy(2), {"held": 1}, "not yet")
                [held] = [h for h in self.held() if "." not in h]
                self.change(name, self.archives / ".removing" / held)
                outcome = self.tidy(2)
                if name == "github_not_answering":
                    # That says nothing about the worktree, so it stays held.
                    self.assertEqual(outcome, {"held": 1})
                    self.assertTrue((self.archives / ".removing" / held / ".git").exists())
                    continue
                self.assertEqual(outcome, {"restored": 1})
                self.assert_whole(path, name, archives=1)
                self.assertEqual(self.list(), [], "and it is left alone for the idle time")


class DecisionTests(Fixture):
    """What counts as finished, beyond one change at a time."""

    def goes(self, path):
        self.gone(path)

    def test_a_branch_the_merge_queue_squashed_closed_and_deleted_goes(self):
        # The queue lands its own squash and closes the pull request, so GitHub never calls it merged.
        path = self.finished("feature")
        head = self.head(path)
        self.git(self.remote, "update-ref", "refs/pull/7/head", head)
        self.git(self.remote, "update-ref", "-d", "refs/heads/feature")
        self.goes(path)
        self.assertEqual(self.journal()[-1]["github_ref"], "refs/pull/7/head")
        self.assertTrue(self.git(self.repo, "rev-parse", "--verify", "refs/heads/feature"), "the branch stays")

    def test_an_earlier_commit_of_a_pushed_branch_goes(self):
        path = self.finished("feature")
        other = self.home / "other"
        self.git(self.repo, "worktree", "add", "-q", "--detach", str(other), "feature")
        self.commit(other, "later\n")
        self.git(other, "push", "-q", "origin", "HEAD:feature")
        self.git(self.repo, "worktree", "remove", "--force", str(other))
        self.goes(path)

    def test_a_stale_local_ref_is_not_evidence(self):
        path = self.finished("feature")
        self.git(self.remote, "update-ref", "-d", "refs/heads/feature")
        self.assertTrue(self.git(self.repo, "rev-parse", "refs/remotes/origin/feature"))
        self.assertEqual(self.listing()["kept"], {"unpushed": 1})
        self.assertTrue(path.exists())

    def test_a_missing_commit_object_proves_nothing(self):
        path = self.finished("feature")
        self.assertFalse(WORKER.reached(self.home, path, ["f" * 40], [self.head(self.repo)]))
        self.assertTrue(WORKER.reached(self.home, path, [self.head(path)], [self.head(path), "f" * 40]))
        with mock.patch.object(WORKER, "git", lambda *a, **o: None if "rev-list" in a else b""):
            self.assertIsNone(WORKER.reached(self.home, path, [self.head(path)], []))
        real = WORKER.reached
        with mock.patch.object(WORKER, "reached", lambda home, repo, commits, tips: None if len(tips) == 1
                               else real(home, repo, commits, tips)):
            self.assertEqual(self.listing()["kept"], {"unknown": 1})

    def test_recent_use_by_git_or_a_recent_file_keeps_it(self):
        path = self.finished("feature")
        soon = time.time() + 6 * DAY
        with mock.patch.object(WORKER, "wall", lambda: soon):
            self.assertEqual(self.listing()["kept"], {"recent": 1})
        # Git's record is old, one file is not, and its times were set back: ctime still tells.
        log = self.admin(path) / "logs/HEAD"
        log.write_bytes(re.sub(rb"> [0-9]+ ", b"> 1000000000 ", log.read_bytes()))
        with mock.patch.object(WORKER, "git_idle", return_value=1), mock.patch.object(WORKER, "wall", lambda: soon):
            for top, dirs, files in os.walk(path, topdown=False):
                for file in (*dirs, *files):
                    os.utime(os.path.join(top, file), ns=(1, 1))
            self.assertEqual(self.listing()["kept"], {"touched": 1})

    def watch_daily(self):
        """The real watch, with a look a day instead of one an hour."""
        self.watched = False
        patch = mock.patch.object(WORKER, "WATCH_GAP", DAY)
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_reboot_does_not_make_a_worktree_look_unused(self):
        # An agent's process sat in it for ten quiet days; the reboot took every process away at once.
        self.watch_daily()
        path = self.finished("feature")
        process = self.process(cwd=path)
        for _ in range(10):
            self.tidy(1)
        shutil.rmtree(process)
        self.assertEqual(self.listing(), {"candidates": [], "kept": {"watched": 1}})
        for _ in range(8):  # the first look after the reboot, and seven days
            self.tidy(1)
            self.assertEqual(self.listing(), {"candidates": [], "kept": {"watched": 1}})
        self.tidy(1)
        [candidate] = self.list()
        # Back in it for one look, and the time starts again; a token from before is no use.
        process = self.process(cwd=path)
        self.tidy()
        shutil.rmtree(process)
        self.assertEqual(self.remove(candidate["token"]), {"status": "skipped", "reason": "watched"})
        self.assertTrue(path.exists())

    def test_a_worktree_nobody_has_watched_stays(self):
        self.watched = False
        self.finished("feature")
        self.assertEqual(self.listing(), {"candidates": [], "kept": {"watched": 1}})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            WORKER.explain(self.home, self.uid)
        self.assertRegex(out.getvalue(), r"(?m)^wait\t.*/feature\t")
        self.assertIn("0 worktrees would go", out.getvalue())

    def test_a_look_that_fails_starts_the_watch_again(self):
        # It may have missed, or already seen, somebody whom a reboot then takes away.
        self.watch_daily()
        self.finished("feature")
        for _ in range(9):
            self.tidy(1)
        # Another cleaner at work does not stop the look, and does not hide who else is there.
        other = self.process()
        (other / "cmdline").write_bytes(b"sh\0retire-worktrees.sh\0--apply\0")
        WORKER.watch(self.home, self.uid)
        shutil.rmtree(other)
        self.assertEqual(len(self.list()), 1)
        for name in ("protected_paths", "write_file"):
            with mock.patch.object(WORKER, name, side_effect=WORKER.Incomplete("unreadable")):
                self.tidy()
            self.assertEqual(self.listing()["kept"], {"watched": 1})
            for _ in range(9):
                self.tidy(1)
            self.assertEqual(len(self.list()), 1)
        WORKER.forget_watch(self.home)
        self.assertEqual(self.listing()["kept"], {"watched": 1})

    def test_github_out_of_reach_does_not_start_the_watch_again(self):
        self.watch_daily()
        self.finished("feature")
        for _ in range(8):
            self.tidy(1)
        self.later += DAY
        real = WORKER.run
        for answer in ({"return_value": None}, {"side_effect": WORKER.Incomplete("command timed out")}):
            asked = mock.Mock(**answer)
            with mock.patch.object(WORKER, "run", lambda home, argv, *args, asked=asked, **options:
                                   asked() if argv[-1] == "rate_limit" else real(home, argv, *args, **options)):
                WORKER.watch(self.home, self.uid)
            asked.assert_called_once()
            self.assertEqual(len(self.list()), 1)

    def test_a_process_that_exits_during_the_look_does_not_stop_it(self):
        proc = self.process(namespace="mnt:[2]")
        (proc / "status").write_text(f"Uid:\t{self.uid}\t{self.uid}\t{self.uid}\t{self.uid}\nState:\tZ (zombie)\nThreads:\t1\n")
        real = WORKER.mounts_of

        def mounts_of(where):
            if where == proc:
                raise OSError(errno.EINVAL, "Invalid argument")
            return real(where)

        with mock.patch.object(WORKER, "mounts_of", mounts_of):
            WORKER.protected_paths(self.home, self.uid)
            # One that is still running, and hides where it is, stops the look as before.
            (proc / "status").write_text(f"Uid:\t{self.uid}\t{self.uid}\t{self.uid}\t{self.uid}\nState:\tS\nThreads:\t1\n")
            with mock.patch.object(WORKER.time, "sleep"), self.assertRaises(OSError):
                WORKER.protected_paths(self.home, self.uid)

    def test_a_watch_with_a_gap_or_a_wrong_clock_starts_again(self):
        self.watch_daily()
        self.finished("feature")
        for _ in range(9):
            self.tidy(1)
        self.assertEqual(len(self.list()), 1)
        note = (self.archives / ".quiet.json").read_bytes()
        self.later += 2 * DAY  # nobody looked, so nobody knows who was in it
        self.assertEqual(self.listing()["kept"], {"watched": 1})
        self.tidy()
        self.assertEqual(self.listing()["kept"], {"watched": 1})
        # A note from the future, or one that makes no sense, is no watch either.
        for text in (note.replace(b'"at": ', b'"at": 9'), b"{}", b"[", b'{"at": 1, "quiet": []}',
                     json.dumps({"at": self.later, "quiet": {str(self.home / "feature"): "x"}}).encode()):
            (self.archives / ".quiet.json").write_bytes(text)
            self.assertEqual(self.listing()["kept"], {"watched": 1})
        # While the clock is wrong nothing is noted.
        self.date = lambda: time.time() - DAY
        with self.assertRaises(WORKER.Incomplete):
            self.tidy()
        self.assertFalse((self.archives / ".quiet.json").exists())

    def test_six_days_are_too_few(self):
        self.finished("feature")
        soon = time.time() + 6 * DAY
        with mock.patch.object(WORKER, "wall", lambda: soon):
            self.assertEqual(self.list(), [])
        self.assertEqual(len(self.list()), 1)

    def test_a_wrong_clock_stops_everything(self):
        path = self.finished("feature")
        for skew in (-WORKER.CLOCK_SKEW - 60, WORKER.CLOCK_SKEW + 60, 40 * DAY):
            with mock.patch.object(self, "date", lambda skew=skew: time.time() + skew), \
                    self.assertRaises(WORKER.Incomplete):
                self.listing()
        with self.assertRaises(WORKER.Incomplete):
            WORKER.check_clock(b"HTTP/2.0 200 OK\nServer: x")
        self.assertTrue(path.exists())

    def test_only_known_places_and_plain_names(self):
        for folder in ("deep/er", "worktrees", ".cache/x-wt", ".cache/other", "app/.claude/worktrees"):
            (self.home / folder).mkdir(parents=True)
        known = [self.finished("a", "worktrees"), self.finished("b", ".cache/x-wt"),
                 self.finished("c", "app/.claude/worktrees"), self.finished("d")]
        unknown = [self.finished("e", "deep/er"), self.finished("f", ".cache/other"), self.finished(".g")]
        outside = self.base / "outside"
        self.git(self.repo, "worktree", "add", "-q", "--detach", str(outside), "main")
        answer = self.listing()
        self.assertEqual(len(answer["candidates"]), len(known))
        self.assertEqual(answer["kept"], {"outside": len(unknown) + 1})
        for candidate in answer["candidates"]:
            self.assertEqual(self.remove(candidate["token"]), {"status": "held"})
        self.assertEqual(self.tidy(4), {"finished": 4})
        self.assertTrue(all(p.exists() for p in (*unknown, outside, self.repo)))
        self.assertFalse(any(p.exists() for p in known))

    def test_a_symbolic_link_in_its_place_is_never_followed(self):
        path = self.finished("feature")
        [candidate] = self.list()
        real = self.base / "elsewhere"
        path.rename(real)
        path.symlink_to(real)
        self.assertEqual(self.listing()["candidates"], [])
        self.assertEqual(self.remove(candidate["token"])["status"], "skipped")
        self.assertTrue((real / ".scratch/notes.md").exists())

    def test_the_default_branch_and_the_main_checkout_are_never_candidates(self):
        self.git(self.repo, "checkout", "-q", "-b", "side")
        self.git(self.repo, "worktree", "add", "-q", str(self.home / "trunk"), "main")
        self.assertEqual(self.listing(), {"candidates": [], "kept": {"default": 1}})

    def test_a_lazily_fetched_clone_or_another_host_is_left_alone(self):
        self.finished("feature")
        self.git(self.repo, "config", "remote.origin.promisor", "true")
        self.assertEqual(self.listing()["kept"], {"repository": 1})
        self.git(self.repo, "config", "--unset", "remote.origin.promisor")
        self.origin_url = b"ssh://some-other-host/private/repo\n"
        self.assertEqual(self.listing()["kept"], {"remote": 1})
        self.assertEqual(self.asked, 0)

    def test_a_folder_that_is_not_a_worktree_is_only_listed(self):
        (self.home / "worktrees/notes").mkdir(parents=True)
        self.finished("a", "worktrees")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            WORKER.explain(self.home, self.uid, inspect_all=True)
        self.assertIn(f"list\t{self.home}/worktrees/notes\tnot a worktree; never removed", out.getvalue())
        self.assertIn(f"retire\t{self.home}/worktrees/a\t", out.getvalue())
        self.assertTrue((self.home / "worktrees/a").exists())
        self.assertFalse(self.archives.exists(), "explaining writes nothing")

    def test_what_a_tool_printed_or_an_old_record_is_no_claim(self):
        path = self.finished("feature")
        printed = {"type": "user", "message": {"content": [{"type": "tool_result", "content": f"{path}"}]},
                   "toolUseResult": {"stdout": str(path)}}
        self.session(printed)
        self.session({"payload": {"type": "function_call_output", "output": str(path)}}, ".codex/sessions/a.jsonl")
        self.session({"type": "assistant", "message": {"content": f"in {path}"}}, when=self.later - 8 * DAY)
        self.session({"type": "assistant", "message": {"content": "in feature-2 and my.feature"}})
        saved = self.home / ".claude/projects/x/tool-results/1.txt"
        saved.parent.mkdir(parents=True)
        saved.write_text(str(path))
        os.utime(saved, (self.later, self.later))
        self.assertEqual(len(self.list()), 1)

    def test_a_record_with_no_date_or_no_sense_is_a_claim(self):
        for line in ('{"type": "x", "text": "feature"}', "not json, feature", '["feature"]'):
            with self.subTest(line):
                path = self.home / "feature"
                if not path.exists():
                    self.finished("feature")
                file = self.home / ".claude/projects/x/s.jsonl"
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(line + "\n")
                os.utime(file, (self.later, self.later))
                self.assertEqual(self.listing()["kept"], {"claimed": 1})

    def test_an_undated_copy_counts_only_without_its_dated_original(self):
        self.finished("feature")
        call = {"content": [{"type": "tool_use", "id": "t1", "input": {"command": "cd feature"}}]}
        self.session({"type": "assistant", "message": call}, when=self.later - 20 * DAY)
        file = self.home / ".claude/projects/x/s.jsonl"
        with file.open("a") as out:
            out.write(json.dumps({"type": "api-request-blob", "message": call}) + "\n")
        os.utime(file, (self.later, self.later))
        self.assertEqual(len(self.list()), 1)
        with file.open("a") as out:
            out.write(json.dumps({"type": "api-request-blob", "message": {"content": [
                {"type": "tool_use", "id": "t2", "input": {"command": "cd feature"}}]}}) + "\n")
        os.utime(file, (self.later, self.later))
        self.assertEqual(self.listing()["kept"], {"claimed": 1})

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_what_is_closed_to_the_account_does_not_stop_the_listing(self):
        self.finished("feature")
        database = self.repo / "pgdata"
        tool = self.home / ".local/bin/tool"
        tool.parent.mkdir(parents=True)
        tool.write_text("feature\n")
        database.mkdir()
        for closed in (database, tool):
            closed.chmod(0)
            self.addCleanup(closed.chmod, 0o700)
        self.assertEqual(len(self.list()), 1)
        # Open to one of the account's groups, it is open to the account, though not to this scan.
        for grouped in (database, tool):
            grouped.chmod(0o050)
            with self.assertRaises(WORKER.Incomplete):
                self.listing()
            with mock.patch.object(WORKER.os, "getgrouplist", return_value=[]):
                self.assertEqual(len(self.list()), 1)
                with mock.patch.object(WORKER.os, "listxattr", return_value=["system.posix_acl_access"]), \
                        self.assertRaises(WORKER.Incomplete):
                    self.listing()
            grouped.chmod(0)
        tool.chmod(0o700)
        self.assertEqual(self.listing()["kept"], {"claimed": 1})

    def test_a_date_inside_an_entry_is_not_the_entry_s_own(self):
        self.finished("feature")
        file = self.home / ".claude/projects/x/s.jsonl"
        call = {"type": "tool_use", "id": "t1", "input": {"command": "cd feature", "timestamp": "2020-01-01T00:00:00Z"}}
        file.parent.mkdir(parents=True)
        file.write_text(json.dumps({"type": "api-request-blob", "message": {"content": [call]}}) + "\n")
        os.utime(file, (self.later, self.later))
        self.assertEqual(self.listing()["kept"], {"claimed": 1})

    def test_a_snapshot_has_the_date_inside_it(self):
        self.finished("feature")
        file = self.home / ".claude/projects/x/s.jsonl"
        file.parent.mkdir(parents=True)
        for age, kept in ((20, {}), (1, {"claimed": 1})):
            stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(self.later - age * DAY))
            file.write_text(json.dumps({"type": "file-history-snapshot", "snapshot": {
                "timestamp": stamp, "trackedFileBackups": {"/x/feature/a.py": {}}}}) + "\n")
            os.utime(file, (self.later, self.later))
            self.assertEqual(self.listing()["kept"], kept)

    def test_a_record_larger_than_the_limit_is_read_line_by_line(self):
        self.finished("feature")
        self.finished("other")
        for _ in range(40):
            self.session({"type": "user", "message": {"content": [{"type": "tool_result", "content": "feature " * 50}]}})
        with mock.patch.object(WORKER, "STORE_LIMIT", 2000):
            self.assertEqual(len(self.list()), 2)
            self.session({"type": "assistant", "message": {"content": "in feature"}})
            self.assertEqual(self.listing()["kept"], {"claimed": 1})
            # One line past the limit is not skipped: every name in the file then counts, whatever its date.
            self.session({"type": "assistant", "message": {"content": "x" * 300_000 + " other"}},
                         when=self.later - 20 * DAY)
            os.utime(self.home / ".claude/projects/x/s.jsonl", (self.later, self.later))
            self.assertEqual(self.listing()["kept"], {"claimed": 2})

    def test_an_unreadable_record_stops_the_listing(self):
        if not self.uid:
            self.skipTest("root reads every file")
        self.finished("feature")
        self.session({"type": "assistant", "message": "x"})
        (self.home / ".claude/projects/x/s.jsonl").chmod(0)
        with self.assertRaises(WORKER.Incomplete):
            self.listing()

    def test_another_cleaner_running_or_holding_the_lock_stops_this_one(self):
        self.finished("feature")
        (self.process() / "cmdline").write_bytes(b"bash\0tools/coordinator/retire-worktrees.sh\0--apply\0")
        with self.assertRaises(WORKER.Incomplete):
            self.listing()
        with WORKER.cleanup_lock(self.home), self.assertRaises(WORKER.Incomplete), WORKER.cleanup_lock(self.home):
            self.fail("two cleaners at once")

    def test_another_owner_or_disk_inside_it_keeps_it(self):
        path = self.finished("feature")
        end = WORKER.clock() + 60
        WORKER.seal(path, self.uid, self.device, end)
        for uid, device in ((self.uid + 1, self.device), (self.uid, self.device + 1)):
            with self.assertRaises(WORKER.NotIdle):
                WORKER.seal(path, uid, device, end)

    def test_the_list_names_what_goes_next_for_a_person_to_read_first(self):
        path = self.finished("feature")
        self.watched = False
        self.assertEqual(self.list(), [])
        note = self.archives / "next.txt"
        self.assertRegex(note.read_text(), rf"(?m)^wait\t0 MiB\t{self.head(path)}\t{re.escape(str(path))}$")
        self.watched = True
        self.assertEqual(len(self.list()), 1)
        self.assertRegex(note.read_text(), rf"(?m)^go\t0 MiB\t{self.head(path)}\t{re.escape(str(path))}$")
        self.assertEqual(note.stat().st_mode & 0o777, 0o600)
        self.assertTrue(path.exists())

    def test_oldest_first(self):
        older, newer = self.finished("older"), self.finished("newer")
        for path, ns in ((newer, 200), (older, 100)):
            admin = self.admin(path)
            for file in (path, path / ".git", admin / "HEAD", admin / "logs/HEAD"):
                os.utime(file, ns=(ns, ns))
        self.assertEqual([c["age_ns"] for c in self.list()], [100, 200])

    def test_a_dangling_publishing_link_stops_the_listing(self):
        self.finished("feature")
        link = self.base / "dangling"
        link.symlink_to(self.base / "absent")
        with mock.patch.object(WORKER, "PUBLISHED", link), self.assertRaises(OSError):
            self.list()
        # fcvm-metal-arm has no ndev at all: nothing is published there.
        with mock.patch.object(WORKER, "PUBLISHED", self.base / "absent/instances"):
            self.assertEqual(len(self.list()), 1)

    def test_a_different_account_s_process_counts_when_every_process_is_inspected(self):
        path = self.finished("feature")
        (self.process(cwd=path / "src") / "status").write_text("Uid:\t0\t0\t0\t0\n")
        self.assertEqual(len(self.list()), 1)
        self.assertEqual(WORKER.listing(self.home, self.uid, inspect_all=True)["kept"], {"busy": 1})

    def test_an_open_pull_request_this_clone_never_fetched(self):
        path = self.finished("feature")
        self.pulls.append(("upper", "f" * 40))
        self.containing = ["closed", "open"]
        [candidate] = self.list()
        self.assertEqual(self.remove(candidate["token"]), {"status": "skipped", "reason": "open-pr"})
        self.assertTrue(path.exists())
        self.containing = ["closed"]
        self.gone(path)

    def test_a_fork_or_a_clone_that_borrows_history_is_left_alone(self):
        self.finished("feature")
        self.fork = b"true\n"
        self.assertEqual(self.listing()["kept"], {"remote": 1})
        self.fork = b"false\n"
        for name in ("shallow", "objects/info/alternates"):
            (self.repo / ".git" / name).write_text("")
            self.assertEqual(self.listing()["kept"], {"repository": 1})
            (self.repo / ".git" / name).unlink()

    def test_a_file_that_differs_only_in_case(self):
        path = self.finished("feature")
        self.git(self.repo, "config", "core.ignorecase", "true")
        (path / "src/CODE").write_text("a second file Git would call the first\n")
        self.assertEqual(self.listing()["kept"], {"dirty": 1})

    def test_the_comparison_with_the_commit_does_not_need_git_status(self):
        path = self.finished("feature")
        end = WORKER.clock() + 60

        def compare():
            return WORKER.against_commit(self.home, path, self.head(path), [".scratch", "node_modules"],
                                         self.uid, self.device, end)

        self.assertEqual(compare()[0], [])
        for change in (lambda: (path / "new").write_text("x"), lambda: (path / "src/code").unlink(),
                       lambda: os.mkfifo(path / "pipe"), lambda: os.symlink("code", path / "src/link")):
            with self.subTest(change):
                change()
                with self.assertRaises(WORKER.NotIdle):
                    compare()
                self.git(path, "checkout", "-q", "--", ".")
                self.git(path, "clean", "-qfd")
                (path / "pipe").unlink(missing_ok=True)
        (path / "src/code").write_text("edited\n")
        self.assertEqual(compare()[0], ["src/code"])

    def test_a_crontab_that_cannot_be_read_is_not_an_empty_one(self):
        self.finished("feature")
        self.crontab = b"crontabs/me/: fopen: Permission denied\n@failed\n"
        with self.assertRaises(WORKER.Incomplete):
            self.list()
        with mock.patch.object(WORKER.os, "geteuid", return_value=0), \
                mock.patch.object(WORKER, "CRON_SPOOL", self.base), \
                mock.patch.object(WORKER.pwd, "getpwuid", return_value=mock.Mock(pw_name="me")):
            self.assertEqual(WORKER.crontab(self.home, self.uid), b"")
            (self.base / "me").write_text("0 * * * * x\n")
            self.assertEqual(WORKER.crontab(self.home, self.uid), b"0 * * * * x")

    def test_session_records_behind_a_link_stop_the_listing(self):
        self.finished("feature")
        (self.home / ".claude/projects").mkdir(parents=True)
        (self.home / ".claude/projects/y").symlink_to(self.base)
        with self.assertRaises(WORKER.Incomplete):
            self.list()

    def test_the_time_budget_leaves_the_rest_for_later(self):
        self.finished("feature")
        now = iter([0.0, 0.0, 0.0])
        with mock.patch.object(WORKER, "clock", lambda: next(now, WORKER.RANK_SECONDS + 1)):
            self.assertEqual(self.listing(), {"candidates": [], "kept": {"unknown": 1}})


class ProcessTests(Fixture):
    def test_inaccessible_fd_only_allows_a_single_thread_zombie(self):
        tree = self.finished("eligible")
        proc = self.proc / "2147483647"
        proc.mkdir()
        scandir = os.scandir

        def deny_fds(path):
            if path == proc / "fd":
                raise PermissionError(13, "inaccessible fd")
            return scandir(path)

        with mock.patch.object(os, "scandir", side_effect=deny_fds):
            # A missing status file supplies no proof about the failed PID.
            with self.assertRaises(PermissionError):
                WORKER.listing(self.home, self.uid, inspect_all=True)
            for state, threads in (("S (sleeping)", "1"), ("Z (zombie)", "2"), ("Z (zombie)", "")):
                with self.subTest(state=state, threads=threads):
                    (proc / "status").write_text(f"State:\t{state}\nThreads:\t{threads}\n")
                    with self.assertRaises(PermissionError):
                        WORKER.listing(self.home, self.uid, inspect_all=True)
            (proc / "status").write_text("State:\tZ (zombie)\nThreads:\t1\n")
            [candidate] = WORKER.listing(self.home, self.uid, inspect_all=True)["candidates"]
            self.assertEqual(WORKER.retire(self.home, self.uid, candidate["token"], inspect_all=True),
                             {"status": "held"})
        self.assertFalse(tree.exists())

    def test_replaced_pid_with_zombie_status_cannot_excuse_inaccessible_fd(self):
        self.finished("eligible")
        proc = self.proc / "2147483647"
        proc.mkdir()
        scandir = os.scandir

        def replace_pid(path):
            if path == proc / "fd":
                proc.rename(self.base / "old-pid")
                proc.mkdir()
                (proc / "status").write_text("State:\tZ (zombie)\nThreads:\t1\n")
                raise PermissionError(13, "inaccessible fd")
            return scandir(path)

        with mock.patch.object(os, "scandir", side_effect=replace_pid), self.assertRaises(PermissionError):
            WORKER.listing(self.home, self.uid, inspect_all=True)

    def test_root_repository_subprocess_requires_and_drops_to_owner(self):
        with mock.patch.object(WORKER.os, "geteuid", return_value=0), \
             mock.patch.object(WORKER.subprocess, "Popen", side_effect=OSError) as start:
            with self.assertRaises(WORKER.Incomplete):
                WORKER.git(self.home, self.repo, "status")
            start.assert_not_called()
            with mock.patch.object(WORKER, "COMMAND_OWNER", (self.uid, os.getegid())):
                self.assertIsNone(WORKER.git(self.home, self.repo, "status"))
            self.assertEqual(start.call_args.kwargs["user"], self.uid)
            self.assertEqual(start.call_args.kwargs["group"], os.getegid())
            self.assertEqual(start.call_args.kwargs["extra_groups"], [])

    def test_failure_reason_is_available_in_the_account_journal_without_user_data(self):
        import syslog
        for error, reason in ((PermissionError(13, "private token", "/private/path"), "PermissionError errno=13"),
                              (WORKER.Incomplete("command timed out"), "command timed out")):
            with self.subTest(reason=reason), \
                 mock.patch.object(WORKER.sys, "argv", ["worker", "--list"]), \
                 mock.patch.object(WORKER.pwd, "getpwuid", return_value=mock.Mock(pw_dir="/home/fixture")), \
                 mock.patch.object(WORKER, "listing", side_effect=error), \
                 mock.patch.object(syslog, "openlog") as ident, mock.patch.object(syslog, "syslog") as journal, \
                 contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(WORKER.main(), 1)
                self.assertEqual(output.getvalue(), "")
                ident.assert_called_once_with("nextjs-worktree-prune-worker")
                level, message = journal.call_args.args
                self.assertEqual(level, syslog.LOG_WARNING)
                self.assertIn(reason, message)
                self.assertRegex(message, r"main:[0-9]+")
                self.assertNotIn("private", message)
                self.assertNotIn("/home", message)

    def test_reader_aborts_when_stdout_exceeds_its_bound(self):
        with mock.patch.object(WORKER, "OUTPUT_LIMIT", 1024):
            with self.assertRaises(WORKER.Incomplete):
                WORKER.run(self.home, ["/usr/bin/python3", "-I", "-c", "print('x' * 1024)"])


class BuildOutputTests(Fixture):
    """The pass over idle worktrees' ignored node_modules, .next and target."""

    def build_worktree(self, name):
        path = self.worktree(name)
        self.output(path, "node_modules/pkg", ".next/cache", "target/debug", "packages/web/node_modules")
        return path

    def builds(self, apply=True, after=None):
        return WORKER.builds(self.home, self.uid, apply, after)

    def kept(self, path):
        return all((path / name).exists() for name in ("node_modules", ".next", "target"))

    def set_reflog_time(self, path, seconds):
        """Rewrite every HEAD reflog entry's time, as if the worktree was last used then."""
        log = self.admin(path) / "logs/HEAD"
        log.write_bytes(re.sub(rb"> [0-9]+ ([+-][0-9]{4})\t", rb"> %d \1\t" % seconds, log.read_bytes()))

    def test_only_ignored_build_directories_are_removed(self):
        path = self.build_worktree("build")
        # Too deep, a .next the anchored rule does not ignore, and other ignored files.
        self.output(path, "a/b/c/node_modules", "packages/web/.next", "dist")
        (path / "notes.local").write_text("ignored, but not build output")
        preview = self.builds(apply=False)
        self.assertEqual((preview["status"], preview["worktrees"], preview["dirs"], preview["failed"]),
                         ("done", 1, 4, 0))
        self.assertGreaterEqual(preview["bytes"], 4 * 65536)
        self.assertTrue(self.kept(path), "a preview removes nothing")
        result = self.builds()
        self.assertEqual({k: result[k] for k in ("status", "worktrees", "dirs", "bytes", "failed")},
                         {k: preview[k] for k in ("status", "worktrees", "dirs", "bytes", "failed")})
        for gone in ("node_modules", ".next", "target", "packages/web/node_modules"):
            self.assertFalse((path / gone).exists(), gone)
        for kept in ("a/b/c/node_modules/.package-lock.json", "packages/web/.next/trace",
                     "dist/artifact.bin", "notes.local", "src/code", ".gitignore", ".git"):
            self.assertTrue((path / kept).exists(), kept)
        self.assertEqual(self.git(path, "status", "--porcelain", "--untracked-files=no"), b"",
                         "no tracked file changed")
        self.assertNotIn(str(self.home), json.dumps(result), "results carry counts, never paths")

    def test_tracked_target_is_kept(self):
        path = self.build_worktree("tracked")
        (path / "target/keep.txt").write_text("tracked despite the ignore rule")
        self.git(path, "add", "-f", "target/keep.txt")
        self.git(path, "-c", "user.name=F", "-c", "user.email=f@example.com", "commit", "-qm", "track target")
        result = self.builds()
        self.assertEqual(result["dirs"], 3)
        self.assertEqual((path / "target/keep.txt").read_text(), "tracked despite the ignore rule")
        self.assertTrue((path / "target/debug/artifact.bin").exists())
        self.assertFalse((path / "node_modules").exists())

    def test_symlinked_build_directory_and_symlink_targets_are_kept(self):
        path = self.worktree("links")
        store, shared = self.home / "store", self.home / "shared"
        self.output(self.home, "store", "shared")
        (path / "node_modules").symlink_to(store)
        (path / ".next").symlink_to(path / "src")
        self.output(path, "target/debug")
        (path / "target/debug/linked").symlink_to(shared)
        result = self.builds()
        self.assertEqual(result["dirs"], 1)
        self.assertFalse((path / "target").exists())
        self.assertTrue((path / "node_modules").is_symlink())
        self.assertTrue((path / ".next").is_symlink())
        for target in (store / "artifact.bin", shared / "artifact.bin", path / "src/code"):
            self.assertTrue(target.exists(), target)

    def test_interactive_locked_recent_and_busy_worktrees_are_untouched(self):
        paths = {name: self.build_worktree(name) for name in
                 ("interactive", "locked", "recent-file", "recent-reflog", "recent-commit", "cwd", "fd", "mount")}
        marker = self.admin(paths["interactive"]) / "claude-interactive"
        marker.touch()
        os.utime(marker, ns=(1, 1))  # a marker of any age keeps the build output
        self.git(self.repo, "worktree", "lock", str(paths["locked"]))
        future = int((self.later - 86400) * 1e9)
        os.utime(paths["recent-file"] / "src/code", ns=(future, future))
        self.set_reflog_time(paths["recent-reflog"], future // 10**9)
        (paths["recent-commit"] / "src/code").write_text("committed later\n")
        os.utime(paths["recent-commit"] / "src/code", ns=(1, 1))
        when = f"@{future // 10**9} +0000"
        subprocess.run([GIT, "-C", str(paths["recent-commit"]), "commit", "-qam", "later"], check=True, timeout=5,
                       env={**self.environment, "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when})
        self.set_reflog_time(paths["recent-commit"], int(time.time()))  # only the commit time is recent
        pid = self.proc / "2147483647"
        (pid / "fd").mkdir(parents=True)
        (pid / "status").write_text(f"Uid:\t{self.uid}\t{self.uid}\t{self.uid}\t{self.uid}\n")
        (pid / "cwd").symlink_to(paths["cwd"] / "src")
        (pid / "fd/3").symlink_to(paths["fd"] / "node_modules/pkg/artifact.bin")
        with self.mountinfo.open("a") as stream:
            stream.write(f"2 1 8:1 / {paths['mount']}/target rw - ext4 /dev/test rw\n")
        result = self.builds()
        self.assertEqual((result["worktrees"], result["dirs"]), (0, 0))
        for name, path in paths.items():
            self.assertTrue(self.kept(path), name)

    def test_git_status_rewriting_index_and_head_does_not_count_as_use(self):
        path = self.build_worktree("read-only-use")
        future = int((self.later - 86400) * 1e9)
        admin = self.admin(path)
        for name in ("index", "HEAD"):
            os.utime(admin / name, ns=(future, future))
        self.assertEqual(self.builds()["worktrees"], 1)
        self.assertFalse((path / "node_modules").exists())

    def test_a_recent_ctime_alone_does_not_count_as_use(self):
        # A hard link made or removed anywhere (a pnpm install) changes a file's
        # ctime. Every file here has a ctime of now and an old mtime.
        path = self.build_worktree("old-mtimes")
        for top, _, files in os.walk(path):
            for name in files:
                os.utime(os.path.join(top, name), ns=(1, 1), follow_symlinks=False)
        os.link(path / "src/code", self.base / "hard-link")
        cutoff = int((time.time() - 60) * 1e9)
        device = self.home.stat().st_dev
        found = WORKER.survey(self.home, path, self.uid, device, cutoff, WORKER.clock() + 60)
        self.assertEqual(len(found), 4)
        os.utime(path / "src/code", ns=(cutoff, cutoff))
        with self.assertRaises(WORKER.NotIdle):
            WORKER.survey(self.home, path, self.uid, device, cutoff, WORKER.clock() + 60)

    def test_nested_clone_keeps_the_whole_worktree(self):
        path = self.build_worktree("nested")
        nested = path / "vendor/lib"
        self.git(self.home, "init", "-q", "-b", "main", str(nested))
        (nested / "target").mkdir()
        (nested / "target/tracked.txt").write_text("the nested clone tracks this")
        self.git(nested, "add", "target/tracked.txt")
        self.git(nested, "-c", "user.name=F", "-c", "user.email=f@example.com", "commit", "-qm", "nested")
        # The outer worktree ignores vendor/lib/target and tracks nothing there.
        self.assertTrue(WORKER.build_ignored(self.home, path, "vendor/lib/target"))
        # A repository inside a build directory keeps that directory only.
        other = self.build_worktree("git-dependency")
        self.git(self.home, "init", "-q", str(other / "node_modules/pkg"))
        result = self.builds()
        self.assertEqual((result["worktrees"], result["dirs"]), (1, 3))
        self.assertTrue((nested / "target/tracked.txt").exists())
        self.assertTrue(self.kept(path))
        self.assertTrue((other / "node_modules/pkg/.git").exists())
        self.assertFalse((other / "target").exists())

    def test_running_executable_or_mapped_library_keeps_the_worktree(self):
        running, mapped, idle = (self.build_worktree(n) for n in ("running", "mapped", "idle"))
        (running / "target/debug/app").write_bytes(b"\x7fELF")
        for pid, link in (("2147483646", running / "target/debug/app"), ("2147483645", None)):
            proc = self.proc / pid
            (proc / "fd").mkdir(parents=True)
            (proc / "status").write_text(f"Uid:\t{self.uid}\t{self.uid}\t{self.uid}\t{self.uid}\n")
            (proc / "cwd").symlink_to("/")
            if link:
                (proc / "exe").symlink_to(link)
        library = mapped / "node_modules/pkg/addon.node"
        library.write_bytes(b"\x7fELF")
        (self.proc / "2147483645/maps").write_text(
            f"7f0000000000-7f0000001000 r-xp 00000000 08:01 12345    {library} (deleted)\n"
            "7f0000002000-7f0000003000 rw-p 00000000 00:00 0 \n")
        result = self.builds()
        self.assertEqual(result["worktrees"], 1)
        self.assertTrue(self.kept(running) and self.kept(mapped))
        self.assertFalse((idle / "node_modules").exists())

    def test_directory_swapped_between_survey_and_removal_is_kept(self):
        for replacement in ("symlink", "directory"):
            with self.subTest(replacement=replacement):
                path = self.build_worktree(f"swap-{replacement}")
                victim = self.home / f"victim-{replacement}"
                self.output(self.home, victim.name)
                measure, swapped = WORKER.measure, []

                def swap(directory, *rest):
                    # Measuring the first directory is the last step before
                    # its recheck; swap it out then.
                    size = measure(directory, *rest)
                    if not swapped:
                        swapped.append(directory)
                        directory.rename(path / "moved-away")
                        if replacement == "symlink":
                            directory.symlink_to(victim)
                        else:
                            directory.mkdir()
                            (directory / "artifact.bin").write_text("new")
                    return size

                with mock.patch.object(WORKER, "measure", swap):
                    result = self.builds()
                self.assertEqual(result["dirs"], 0)
                self.assertTrue((victim / "artifact.bin").exists())
                self.assertTrue((path / "moved-away").is_dir())
                self.assertTrue((swapped[0] / "artifact.bin").exists())
                self.assertTrue(self.kept(path), "no removal after a failed recheck")
                self.git(self.repo, "worktree", "remove", "--force", str(path))

    def test_unremovable_file_is_reported_once_and_the_run_goes_on(self):
        stuck, other = self.build_worktree("stuck"), self.build_worktree("other")
        real = WORKER.delete_tree

        def fails(home, path):
            return (path / "debug").is_dir() is False and real(home, path)  # rm cannot finish a target

        with mock.patch.object(WORKER, "delete_tree", fails):
            result = self.builds()
            self.assertEqual((result["status"], result["failed"], result["worktrees"], result["dirs"]), ("done", 2, 2, 6))
            self.assertEqual(WORKER.tidy(self.home, self.uid)["stranded"], 2)
        # What rm cannot delete is out of the worktree, so no build finds half a target there.
        self.assertEqual(len(list(self.archives.glob(".builds/*/debug"))), 2)
        self.assertEqual(self.tidy(), {}, "and the next run deletes it")
        self.assertEqual(list((self.archives / ".builds").iterdir()), [])
        for gone in ("node_modules", ".next", "target", "packages/web/node_modules"):
            self.assertFalse((stuck / gone).exists(), gone)
        self.assertFalse((other / "target").exists())

    def test_a_file_that_is_not_the_tool_s_or_is_new_keeps_the_directory(self):
        path = self.build_worktree("mixed")
        (path / "target/results.csv").write_text("measured by hand\n")
        new = path / "node_modules/pkg/new.js"
        new.write_text("x")
        os.utime(new, (self.later, self.later))
        (path / "packages/web/node_modules/.env").write_text("mine\n")
        self.git(self.home, "init", "-q", "--bare", str(path / ".next/cache/mirror"))
        self.assertEqual(self.builds()["dirs"], 0)
        self.assertTrue((path / "target/results.csv").exists() and new.exists())

    def test_build_output_waits_for_the_watch_too(self):
        path = self.build_worktree("idle")
        self.watched = False
        self.assertEqual(self.builds()["dirs"], 0)
        self.assertTrue(self.kept(path))
        self.watched = True
        self.assertGreater(self.builds()["dirs"], 0)

    def test_a_claimed_worktree_keeps_its_build_output(self):
        path = self.build_worktree("claimed")
        self.session({"type": "assistant", "message": "in claimed"})
        self.assertEqual(self.builds()["dirs"], 0)
        self.assertTrue(self.kept(path))

    def test_a_build_directory_swapped_at_the_last_moment_goes_back(self):
        path = self.build_worktree("swapped")
        real = WORKER.remove_build

        def swap(scan, tree, directory, *rest):
            if directory.name == "target":
                directory.rename(path / "old-target")
                directory.mkdir()
                (directory / "work.txt").write_text("not what was looked at\n")
            return real(scan, tree, directory, *rest)

        with mock.patch.object(WORKER, "remove_build", swap):
            self.assertEqual(self.builds()["failed"], 1)
        self.assertEqual((path / "target/work.txt").read_text(), "not what was looked at\n")

    def test_killed_after_the_rename_a_build_directory_goes_back(self):
        path = self.build_worktree("killed")
        real = WORKER.measure

        def dies(directory, *rest):
            if ".builds" in str(directory):
                raise KeyboardInterrupt
            return real(directory, *rest)

        with mock.patch.object(WORKER, "measure", dies), self.assertRaises(KeyboardInterrupt):
            self.builds()
        self.assertFalse(self.kept(path))
        self.assertEqual(self.tidy(), {})
        self.assertTrue(self.kept(path))

    def test_another_project_s_build_folder_on_a_command_line_is_not_use(self):
        path = self.build_worktree("quiet")
        (self.process() / "cmdline").write_bytes(b"node\0/srv/other/node_modules/.bin/next\0")
        self.assertEqual((self.builds()["dirs"], self.kept(path)), (4, False))

    def test_main_checkout_is_untouched(self):
        self.output(self.repo, "node_modules/pkg", "target/debug")
        linked = self.build_worktree("linked")
        self.assertEqual(self.builds()["worktrees"], 1)
        self.assertTrue((self.repo / "node_modules/pkg/artifact.bin").exists())
        self.assertTrue((self.repo / "target/debug/artifact.bin").exists())
        self.assertFalse((linked / "node_modules").exists())

    def test_oldest_first_and_stops_when_pressure_clears(self):
        older, newer = self.build_worktree("older"), self.build_worktree("newer")
        base = int(time.time())
        self.set_reflog_time(older, base + 10)
        self.set_reflog_time(newer, base + 20)
        with mock.patch.object(WORKER, "pressure", lambda home: (older / "node_modules").exists()):
            result = self.builds()
        self.assertEqual((result["status"], result["worktrees"]), ("healthy", 1))
        self.assertFalse((older / "node_modules").exists())
        self.assertTrue(self.kept(newer))
        with mock.patch.object(WORKER, "pressure", return_value=False):
            self.assertEqual(self.builds()["status"], "healthy")
        self.assertTrue(self.kept(newer))

    def test_time_budget_returns_a_cursor_that_the_next_pass_continues(self):
        older, newer = self.build_worktree("older"), self.build_worktree("newer")
        base = int(time.time())
        self.set_reflog_time(older, base + 10)
        self.set_reflog_time(newer, base + 20)
        now = [0.0]
        survey = WORKER.survey

        def slow(*args):
            found = survey(*args)
            now[0] = WORKER.BUILD_SECONDS + 1  # the budget runs out during the first worktree
            return found

        with mock.patch.object(WORKER, "clock", lambda: now[0]), mock.patch.object(WORKER, "survey", slow), \
                mock.patch.object(WORKER.Scan, "same_clock"):
            first = self.builds()
        self.assertEqual((first["status"], first["worktrees"]), ("more", 1))
        self.assertTrue(self.kept(newer))
        match = WORKER.CURSOR.fullmatch(first["next"])
        second = self.builds(after=(int(match[1]), match[2]))
        self.assertEqual((second["status"], second["worktrees"]), ("done", 1))
        self.assertFalse((newer / "node_modules").exists())

    def test_build_modes_run_from_the_command_line_and_after_needs_one(self):
        for argv, apply in ((["worker", "--builds"], False), (["worker", "--clean-builds"], True)):
            with mock.patch.object(WORKER.sys, "argv", argv), \
                 mock.patch.object(WORKER.pwd, "getpwuid", return_value=mock.Mock(pw_dir="/home/fixture", pw_uid=1)), \
                 mock.patch.object(WORKER, "builds", return_value={"status": "done"}) as run, \
                 mock.patch.object(WORKER, "cleanup_lock", return_value=contextlib.nullcontext()), \
                 mock.patch.object(WORKER, "retire", side_effect=AssertionError("worktree pass ran")), \
                 contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(WORKER.main(), 0)
            self.assertEqual(run.call_args.args[2], apply)
            self.assertEqual(json.loads(out.getvalue()), {"status": "done"})
        with mock.patch.object(WORKER.sys, "argv", ["worker", "--list", "--after", "1:" + "a" * 64]), \
             contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            WORKER.main()



class RetireTests(Fixture):
    """The archive, the removal, the undo, and what an interruption leaves."""

    def scratch(self, path):
        (path / ".scratch/sub").mkdir(parents=True, exist_ok=True)
        (path / ".scratch/notes.md").write_text("keep me\n")
        (path / ".scratch/sub/run.log").write_text("log\n")
        os.symlink("notes.md", path / ".scratch/link")
        os.symlink("/nowhere/at all", path / ".scratch/absolute")
        self.output(path, ".scratch/node_modules")
        (path / "app.local").write_text("SECRET=1\n")
        (path / "app.local").chmod(0o600)

    def go(self, path):
        [candidate] = self.list()
        answer = self.remove(candidate["token"])
        return answer

    def test_it_goes_in_two_steps_and_comes_back_from_either_with_one_command(self):
        path = self.finished("feature")
        self.scratch(path)
        (path / "empty/inside").mkdir(parents=True)
        (path / "src").chmod(0o700)
        head = self.head(path)
        inode = path.stat().st_ino

        def assert_back():
            self.assertEqual(self.head(path), head)
            self.assertEqual(self.git(path, "branch", "--show-current"), b"feature\n")
            self.assertEqual(self.git(path, "status", "--porcelain"), b"")
            self.assertEqual((path / ".scratch/notes.md").read_text(), "keep me\n")
            self.assertEqual(os.readlink(path / ".scratch/absolute"), "/nowhere/at all")
            self.assertEqual((path / "app.local").stat().st_mode & 0o777, 0o600)
            self.assertEqual((path / "src").stat().st_mode & 0o777, 0o700)
            self.assertTrue((path / "empty/inside").is_dir())
            self.assertNotIn(b"\nlocked", self.git(self.repo, "worktree", "list", "--porcelain"))

        self.assertEqual(self.go(path), {"status": "held"})
        self.assertFalse(path.exists())
        self.git(self.repo, "worktree", "prune", "--expire=now")
        [archive] = self.archived()
        self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
        members = self.members(archive)
        self.assertEqual(members["worktree/.scratch/notes.md"], b"keep me\n")
        # A build directory Git ignores whole is not kept; one inside kept files is.
        self.assertFalse([m for m in members if m.startswith("worktree/node_modules")])
        self.assertIn("worktree/.scratch/node_modules/.package-lock.json", members)
        manifest = json.loads(members["MANIFEST.json"])
        self.assertEqual((manifest["worktree"], manifest["head"], manifest["branch"]), (str(path), head, "feature"))
        self.assertIn(str(path), self.restore().stdout)
        back = self.restore(path)
        self.assertEqual(back.returncode, 0, back.stderr)
        self.assertEqual(path.stat().st_ino, inode, "the very same folder")
        assert_back()
        self.assertEqual(self.held(), [])
        self.assertNotIn(str(path), self.restore().stdout)

        self.later += 10 * DAY  # restoring counts as use
        self.gone(path)
        self.assertNotIn(b"feature", self.git(self.repo, "worktree", "list"))
        logged = self.journal()
        self.assertEqual([row["outcome"] for row in logged], ["held", "restored", "held", "deleting", "removed"])
        self.assertEqual((logged[-1]["worktree"], logged[-1]["commit"]), (str(path), head))
        back = self.restore(path)
        self.assertEqual(back.returncode, 0, back.stderr)
        assert_back()
        self.assertNotEqual(self.restore(path).returncode, 0, "never over an existing folder")

    def test_every_commit_it_knew_survives_github_and_gc(self):
        path = self.worktree("feature")
        lost = self.commit(path, "a first version, then amended away\n")
        (path / "src/code").write_text("the pushed version\n")
        self.git(path, "commit", "-qa", "--amend", "-m", "pushed")
        self.git(path, "checkout", "-q", "--detach")
        self.git(path, "push", "-q", "origin", "HEAD:refs/heads/shared")
        head = self.head(path)
        saved = self.git(path, "commit-tree", "-m", "saved", "HEAD^{tree}").decode().strip()
        (self.admin(path) / "SAVED_HEAD").write_text(saved + "\n")
        self.gone(path)
        # Its branch goes everywhere, GitHub included, and the clone is swept.
        self.git(self.remote, "update-ref", "-d", "refs/heads/shared")
        self.git(self.repo, "branch", "-D", "feature")
        self.git(self.repo, "update-ref", "-d", "refs/remotes/origin/shared")
        self.git(self.repo, "reflog", "expire", "--expire=now", "--all")
        self.git(self.repo, "gc", "-q", "--prune=now")
        back = self.restore(path)
        self.assertEqual(back.returncode, 0, back.stderr)
        self.assertEqual(self.head(path), head)
        self.assertEqual(self.git(path, "show", lost + ":src/code"), b"a first version, then amended away\n")
        self.assertIn(lost[:7].encode(), self.git(path, "reflog"), "and its reflog leads to them")
        self.assertEqual(self.git(path, "log", "-1", "--format=%s", "SAVED_HEAD"), b"saved\n")

    def test_the_kept_commits_go_with_the_archive(self):
        path = self.finished("feature")
        self.gone(path)
        self.assertIn(b"refs/worktree-archive/", self.git(self.repo, "for-each-ref"))
        os.utime(self.archived()[0], (1, 1))
        self.assertEqual(self.tidy(), {"deleted": 1})
        self.assertNotIn(b"refs/worktree-archive/", self.git(self.repo, "for-each-ref"))

    def test_restore_when_the_branch_moved_or_went(self):
        path = self.finished("feature")
        head = self.head(path)
        self.gone(path)
        self.git(self.repo, "branch", "-f", "feature", "main")
        self.assertEqual(self.restore(path).returncode, 0)
        self.assertEqual((self.head(path), self.git(path, "branch", "--show-current")), (head, b""))
        self.git(self.repo, "worktree", "remove", "--force", str(path))
        self.git(self.repo, "branch", "-D", "feature")
        self.assertEqual(self.restore(self.archived()[0]).returncode, 0, "by its archive, too")
        self.assertEqual(self.git(path, "branch", "--show-current"), b"feature\n")

    def test_bytes_a_filter_hides_from_git_come_back(self):
        self.git(self.repo, "config", "filter.strip.clean", "sed /^note/d")
        (self.repo / ".gitattributes").write_text("*.nb filter=strip\n")
        self.git(self.repo, "add", ".gitattributes")
        self.git(self.repo, "commit", "-qm", "filter")
        self.push()
        path = self.worktree("feature")
        (path / "x.nb").write_text("code\nnote: hours of results\n")
        self.git(path, "add", "x.nb")
        self.git(path, "commit", "-qm", "notebook")
        self.git(path, "push", "-q", "origin", "feature")
        self.assertEqual(self.git(path, "status", "--porcelain"), b"", "Git sees no difference")
        self.gone(path)
        self.assertEqual(self.restore(path).returncode, 0)
        self.assertEqual((path / "x.nb").read_text(), "code\nnote: hours of results\n")

    def test_somebody_s_file_among_build_output_is_archived(self):
        path = self.finished("feature")
        self.output(path, "target/debug", ".next/cache")
        (path / "target/checkouts").mkdir()
        (path / "target/checkouts/results.csv").write_text("measured by hand\n")
        (path / "node_modules/notes.txt").write_text("mine\n")
        (path / ".next/trace.txt").write_text("mine\n")
        mine = ["node_modules/.data/dev.sqlite", "node_modules/@me/notes.md", "target/debug/results.csv",
                "target/tmp/bench.csv", "target/runs/results.csv", "target/aarch64-apple-ios/a.csv",
                "target/aarch64-apple-ios/debug/b.csv"]
        for name in mine:
            (path / name).parent.mkdir(parents=True, exist_ok=True)
            (path / name).write_text("mine\n")
        (path / "target/runs/release").mkdir()
        (path / "target/runs/release/.cargo-lock").touch()
        (path / "target/debug/libapp.rlib").write_text("built\n")
        (path / "target/aarch64-apple-ios/debug/.cargo-lock").touch()
        self.gone(path)
        members = self.members(self.archived()[0])
        self.assertEqual(members["worktree/target/checkouts/results.csv"], b"measured by hand\n")
        self.assertEqual(members["worktree/node_modules/notes.txt"], b"mine\n")
        self.assertIn("worktree/.next/trace.txt", members)
        for name in mine:
            self.assertEqual(members["worktree/" + name], b"mine\n")
        self.assertFalse([m for m in members if "libapp" in m or "/pkg" in m or "cache" in m or "apple-ios/debug/.cargo" in m])

    def test_a_folder_named_like_build_output_without_its_tool_s_file_is_archived(self):
        path = self.finished("feature")
        (path / "target").mkdir()
        (path / "target/results.csv").write_text("measured by hand\n")
        self.gone(path)
        self.assertEqual(self.members(self.archived()[0])["worktree/target/results.csv"], b"measured by hand\n")

    def test_over_a_size_bound_it_stays(self):
        path = self.finished("feature")
        (path / ".scratch/huge.bin").write_bytes(b"z" * 4096)
        [candidate] = self.list()
        for limit, value in (("ARCHIVE_LIMIT", 1024), ("ARCHIVE_TOTAL", 1024), ("ARCHIVE_SPACE", 1 << 60)):
            with self.subTest(limit), mock.patch.object(WORKER, limit, value):
                self.assertEqual(self.listing()["kept"], {"archive": 1})
                self.assertEqual(self.remove(candidate["token"]), {"status": "skipped", "reason": "archive"})
        self.assertTrue((path / ".scratch/huge.bin").exists())
        self.assertEqual(self.archived(), [])

    def test_an_archive_that_does_not_read_back_keeps_the_worktree(self):
        path = self.finished("feature")
        self.scratch(path)
        [candidate] = self.list()
        real_open = tarfile.open
        empty = io.BytesIO()
        with real_open(fileobj=empty, mode="w"):
            pass

        def truncated(*args, mode="r", **kwargs):
            if mode == "r|":  # the read-back sees an archive with no members
                return real_open(fileobj=io.BytesIO(empty.getvalue()), mode=mode)
            return real_open(*args, mode=mode, **kwargs)

        with mock.patch.object(WORKER.tarfile, "open", truncated):
            self.assertEqual(self.remove(candidate["token"]), {"status": "skipped", "reason": "archive"})
        self.assertTrue((path / ".scratch/notes.md").exists())
        self.assertEqual(self.archived(), [])

    def test_only_this_cleaners_old_archives_expire(self):
        app = self.archives / "app"
        app.mkdir(parents=True)
        old = app / "wt-01234567-0123456789ab-20260101T000000Z.tar.gz"
        fresh = app / "wt-01234567-0123456789ab-20260901T000000Z.tar.gz"
        other = app / "notes.txt"
        for file in (old, fresh, other):
            file.write_text("x")
        ancient = time.time() - 200 * 86400
        for file in (old, other):
            os.utime(file, (ancient, ancient))
        self.list()
        self.remove("0" * 64)
        self.assertTrue(old.exists())  # listing and removal never expire archives
        # Its own mode, which the driver sends on applying runs whether or not anything is eligible.
        self.assertEqual(WORKER.expire_archives(self.home, self.uid, self.home.stat().st_dev), 1)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists() and other.exists())

    def test_expiry_skips_a_directory_on_another_disk(self):
        mounted = self.archives / "backup"
        mounted.mkdir(parents=True)
        old = mounted / "wt-01234567-0123456789ab-20260101T000000Z.tar.gz"
        old.write_text("x")
        ancient = time.time() - 200 * 86400
        os.utime(old, (ancient, ancient))
        real_fstat = os.fstat
        inode = mounted.stat().st_ino

        def other_disk(fd):
            info = real_fstat(fd)
            if info.st_ino == inode:  # the mounted directory reports another device
                values = list(info)
                values[2] = info.st_dev + 1
                return os.stat_result(values)
            return info

        with mock.patch.object(WORKER.os, "fstat", other_disk):
            self.assertEqual(WORKER.expire_archives(self.home, self.uid, self.home.stat().st_dev), 0)
        self.assertTrue(old.exists())

    def test_two_worktrees_with_one_name_and_head_keep_two_archives(self):
        first = self.finished("feature")
        self.scratch(first)
        (self.home / "worktrees").mkdir()
        second = self.home / "worktrees/feature"
        self.git(self.repo, "worktree", "add", "-q", "-b", "feature-copy", str(second), "feature")
        self.scratch(second)
        (second / ".scratch/notes.md").write_text("second copy\n")
        real_gmtime = time.gmtime
        with mock.patch.object(WORKER.time, "gmtime", lambda *_: real_gmtime(0)):  # the same second
            candidates = self.list()
            self.assertEqual(len(candidates), 2)
            for candidate in candidates:
                self.assertEqual(self.remove(candidate["token"]), {"status": "held"})
        archives = self.archived()
        self.assertEqual(len(archives), 2)
        notes = {self.members(a)["worktree/.scratch/notes.md"] for a in archives}
        self.assertEqual(notes, {b"keep me\n", b"second copy\n"})

    def test_an_ignored_file_named_like_build_output_is_archived(self):
        path = self.finished("feature")
        (path / "target").write_text("user data, not a build directory\n")
        [candidate] = self.list()
        self.assertEqual(self.remove(candidate["token"]), {"status": "held"})
        [archive] = self.archived()
        self.assertEqual(self.members(archive)["worktree/target"], b"user data, not a build directory\n")

    def test_a_damaged_archive_keeps_the_worktree(self):
        path = self.finished("feature")
        self.scratch(path)
        [candidate] = self.list()
        real_fsync = os.fsync
        done = []

        def damage(fd):
            if not done and stat_is_file(fd):
                done.append(1)
                os.ftruncate(fd, os.fstat(fd).st_size - 4)  # lose the gzip length trailer
            return real_fsync(fd)

        with mock.patch.object(WORKER.os, "fsync", damage):
            self.assertEqual(self.remove(candidate["token"]), {"status": "skipped", "reason": "archive"})
        self.assertTrue(done)
        self.assertTrue((path / ".scratch/notes.md").exists())
        self.assertEqual(self.archived(), [])


    def test_as_root_the_archive_is_written_as_the_account_with_no_chown(self):
        path = self.finished("feature")
        self.scratch(path)
        calls = []
        effective = [0]

        def record(name):
            def call(*args):
                calls.append((name, *args))
                if name == "seteuid":
                    effective[0] = args[0]
            return call

        def refuse(*args, **kwargs):
            raise AssertionError("chown as root")

        archive = WORKER.archive_ignored
        def checked(*args):
            result = archive(*args)
            self.assertEqual(effective[0], 0)  # root again once the file work ends
            return result

        with mock.patch.object(WORKER, "COMMAND_OWNER", (1234, 5678)), \
                mock.patch.object(WORKER.os, "geteuid", lambda: effective[0]), \
                mock.patch.object(WORKER.os, "getgroups", lambda: [0]), \
                mock.patch.object(WORKER.os, "setgroups", record("setgroups")), \
                mock.patch.object(WORKER.os, "setegid", record("setegid")), \
                mock.patch.object(WORKER.os, "seteuid", record("seteuid")), \
                mock.patch.object(WORKER.os, "chown", refuse), mock.patch.object(WORKER.os, "fchown", refuse), \
                mock.patch.object(WORKER, "run", lambda *a, **k: self.fail("a command ran during the archive")):
            # The archive step alone, as the root-run worker calls it.
            archived, _ = checked(self.home, self.uid, self.home.stat().st_dev, self.repo, path,
                                  "0" * 40, [".scratch", "app.local"], time.monotonic() + 60)
        self.assertTrue(archived.exists())
        self.assertEqual(calls[:3], [("setgroups", [5678]), ("setegid", 5678), ("seteuid", 1234)])
        self.assertEqual(calls[3:], [("seteuid", 0), ("setegid", 0), ("setgroups", [0])])
        self.assertEqual(len(self.archived()), 1)

    def test_a_file_that_grows_past_the_limit_while_copying_stops_the_archive(self):
        path = self.finished("feature")
        self.scratch(path)
        (path / ".scratch/grow.bin").write_bytes(b"a" * 100)
        [candidate] = self.list()
        real = WORKER.fingerprint
        calls = []

        def grow(*args):
            result = real(*args)
            calls.append(1)
            if len(calls) == 1:  # after the size check, before the copy
                (path / ".scratch/grow.bin").write_bytes(b"a" * 5000)
            return result

        copied = []
        real_read = WORKER.Hashing.read

        def count(self_, size=-1):
            data = real_read(self_, size)
            copied.append(len(data))
            return data

        with mock.patch.object(WORKER, "ARCHIVE_LIMIT", 1024), mock.patch.object(WORKER, "fingerprint", grow), \
                mock.patch.object(WORKER.Hashing, "read", count):
            self.assertEqual(self.remove(candidate["token"]), {"status": "skipped", "reason": "archive"})
        self.assertLessEqual(sum(copied), 1024)
        self.assertTrue(path.exists())

    def test_a_process_that_appears_between_the_two_last_looks_keeps_it(self):
        path = self.finished("feature")
        [candidate] = self.list()
        real = WORKER.seal

        def starts(where, *rest, **options):
            answer = real(where, *rest, **options)
            if ".removing" in str(where):
                self.process(cwd=where)
            return answer

        with mock.patch.object(WORKER, "seal", starts):
            self.assertEqual(self.remove(candidate["token"]), {"status": "skipped", "reason": "busy"})
        self.assertTrue((path / ".scratch/notes.md").exists())

    def test_a_commit_made_and_dropped_at_the_last_moment(self):
        # HEAD, the branch and the files are as they were; only its reflog knows.
        path = self.finished("feature")
        [candidate] = self.list()
        real = WORKER.recheck

        def last(scan, tree, state, *rest):
            held = Path(state["held"])
            self.git(held, "commit", "-q", "--allow-empty", "-m", "a thought")
            self.git(held, "reset", "-q", "--soft", tree.head)
            return real(scan, tree, state, *rest)

        with mock.patch.object(WORKER, "recheck", last):
            self.assertEqual(self.remove(candidate["token"]), {"status": "skipped", "reason": "operation"})
        self.assert_back(path)

    def test_a_folder_made_in_its_place_is_never_overwritten(self):
        path = self.finished("feature")
        self.assertEqual(self.go(path), {"status": "held"})
        path.mkdir()
        (path / "new").write_text("somebody started again\n")
        self.assertEqual(self.tidy(4), {"stranded": 1})
        self.assertEqual((path / "new").read_text(), "somebody started again\n")
        self.assertNotEqual(self.restore(path).returncode, 0)
        shutil.rmtree(path)
        self.assertEqual(self.restore(path).returncode, 0)
        self.assertEqual((path / ".scratch/notes.md").read_text(), "keep me\n")
        self.assertEqual(self.git(path, "status", "--porcelain"), b"")

    def dies(self, name, function, *calls, days=0):
        """Retire a finished worktree and die inside `function`, on the given call of it."""
        path = self.finished(name)
        [candidate] = self.list()
        real, count = getattr(WORKER, function), []

        def fatal(*args, **options):
            count.append(1)
            if len(count) in (calls or (1,)):
                raise KeyboardInterrupt
            return real(*args, **options)

        if days:
            self.remove(candidate["token"])
        with mock.patch.object(WORKER, function, fatal), self.assertRaises(KeyboardInterrupt):
            self.tidy(days) if days else self.remove(candidate["token"])
        return path

    def assert_back(self, path):
        self.assertEqual((path / ".scratch/notes.md").read_text(), "keep me\n")
        self.assertEqual(self.git(path, "status", "--porcelain"), b"")
        self.assertFalse((self.admin(path) / "locked").exists())
        self.assertEqual(self.held(), [])

    def test_killed_at_any_step_of_the_move_it_is_put_back(self):
        # Whatever it is called: a folder of build output must not be confused with it.
        for name in ("feature", "build-feature"):
            for function, call in (("pin", 1), ("recheck", 1), ("journal", 1), ("write_state", 2)):
                with self.subTest(name=name, function=function):
                    path = self.dies(name, function, call)
                    self.git(self.repo, "worktree", "prune", "--expire=now")
                    self.assertEqual(self.tidy(), {"restored": 1})
                    self.assert_back(path)
                    self.assertEqual(self.tidy(), {})
                    self.tearDown(), self.doCleanups(), self.setUp()

    def test_killed_between_a_rename_and_git_s_note_of_it_it_is_put_back(self):
        path = self.dies("feature", "recheck")
        [held] = [h for h in self.held() if "." not in h]
        # Git renames first, then rewrites the worktree's address: undo the second step.
        (self.admin(self.archives / ".removing" / held) / "gitdir").write_text(f"{path}/.git\n")
        self.git(self.repo, "worktree", "prune", "--expire=now")
        self.assertEqual(self.tidy(), {"restored": 1})
        self.assert_back(path)

    def test_killed_while_putting_it_back_the_next_run_repairs_it(self):
        path = self.dies("feature", "recheck")
        real = WORKER.git

        def dies(home, repo, *args, **options):
            if args[:2] == ("worktree", "repair"):
                raise KeyboardInterrupt
            return real(home, repo, *args, **options)

        with mock.patch.object(WORKER, "git", dies), self.assertRaises(KeyboardInterrupt):
            self.tidy()
        self.assertTrue(path.exists())
        self.git(self.repo, "worktree", "prune", "--expire=now")
        self.assertEqual(self.tidy(), {"restored": 1})
        self.assert_back(path)
        self.assertEqual(len(self.archived()), 1)

    def cut_short(self, change):
        """Hold a finished worktree; its deletion does `change` to it and is then killed."""
        path = self.finished("feature")
        [candidate] = self.list()
        self.remove(candidate["token"])
        real = WORKER.git

        def half(home, repo, *args, **options):
            if args[:2] == ("worktree", "remove"):
                change(Path(args[-1]))
                raise WORKER.Incomplete("command timed out")
            return real(home, repo, *args, **options)

        with mock.patch.object(WORKER, "git", half):
            self.assertEqual(self.tidy(4), {"held": 1})
        return path

    @staticmethod
    def partly(held):
        shutil.rmtree(held / "src")
        (held / ".git").unlink()

    def test_a_deletion_cut_short_is_finished_by_the_next_run(self):
        path = self.cut_short(self.partly)
        self.assertEqual(self.tidy(), {"finished": 1})
        self.assertEqual(self.held(), [])
        self.assertNotIn(b"feature", self.git(self.repo, "worktree", "list"))
        self.assertEqual(self.restore(path).returncode, 0)
        self.assert_back(path)

    def test_a_deletion_cut_short_is_undone_by_restore(self):
        for change in (self.partly, lambda held: shutil.rmtree(held)):
            path = self.cut_short(change)
            back = self.restore(path)
            self.assertEqual(back.returncode, 0, back.stderr)
            self.assert_back(path)
            self.assertEqual(self.git(path, "branch", "--show-current"), b"feature\n")
            self.tearDown(), self.doCleanups(), self.setUp()

    def test_a_half_deleted_worktree_somebody_added_to_is_left(self):
        def file(held):
            (held / "late.txt").write_text("late\n")

        def folder(held):
            (self.home / "mine").mkdir()
            (self.home / "mine/late.txt").write_text("old, moved in\n")
            (self.home / "mine").rename(held / "mine")

        for add in (file, folder):
            self.cut_short(lambda held, add=add: (self.partly(held), add(held)))
            self.assertEqual(self.tidy(), {"stranded": 1})
            self.assertEqual(len(list(self.archives.glob(".removing/**/late.txt"))), 1)
            self.assertEqual(self.restore(self.home / "feature").returncode, 0)
            self.assertEqual(len(list(self.archives.glob(".left/**/late.txt"))), 1, "restoring keeps it too")
            self.tearDown(), self.doCleanups(), self.setUp()

    def test_a_commit_made_in_a_half_deleted_worktree_is_kept(self):
        self.cut_short(lambda held: shutil.rmtree(held / "src"))
        [held] = [h for h in self.held() if "." not in h]
        folder = self.archives / ".removing" / held
        self.git(folder, "checkout", "-q", "--detach")
        self.git(folder, "commit", "-q", "--allow-empty", "-m", "a thought")
        thought = self.head(folder)
        self.assertEqual(self.tidy(), {"stranded": 1})
        self.assertEqual(self.restore(self.home / "feature").returncode, 0)
        self.git(self.repo, "reflog", "expire", "--expire=now", "--all")
        self.git(self.repo, "gc", "-q", "--prune=now")
        self.assertEqual(self.git(self.repo, "log", "-1", "--format=%s", thought), b"a thought\n")

    def test_a_process_that_starts_during_the_last_look_puts_it_back(self):
        path = self.finished("feature")
        self.go(path)
        real, calls = WORKER.seal, []

        def starts(where, *rest, **options):
            answer = real(where, *rest, **options)
            calls.append(1)
            if len(calls) == 2:
                self.process(cwd=where)
            return answer

        with mock.patch.object(WORKER, "seal", starts):
            self.assertEqual(self.tidy(4), {"restored": 1})
        self.assertTrue((path / ".scratch/notes.md").exists())

    def test_a_write_as_it_is_about_to_go_puts_it_back(self):
        path = self.finished("feature")
        self.go(path)
        real = WORKER.git

        def writes(home, repo, *args, **options):
            if args[:2] == ("worktree", "unlock"):
                (Path(args[-1]) / ".scratch/late.txt").write_text("late\n")
            return real(home, repo, *args, **options)

        with mock.patch.object(WORKER, "git", writes):
            self.assertEqual(self.tidy(4), {"restored": 1})
        self.assertEqual((path / ".scratch/late.txt").read_text(), "late\n")

    def test_a_write_during_the_last_look_at_the_processes_puts_it_back(self):
        path = self.finished("feature")
        self.go(path)
        real = WORKER.Scan.look

        def look(scan, names, links=True):
            if self.journal()[-1]["outcome"] == "deleting":
                (names[-1] / ".scratch/late.txt").write_text("late\n")
            return real(scan, names, links)

        with mock.patch.object(WORKER.Scan, "look", look):
            self.assertEqual(self.tidy(4), {"restored": 1})
        self.assertEqual((path / ".scratch/late.txt").read_text(), "late\n")

    def test_somebody_in_it_while_it_is_held_puts_it_back_after_a_reboot_too(self):
        for somebody, looked, outcome in ((False, True, "finished"), (True, True, "restored"), (False, False, "restored")):
            path = self.finished("feature")
            with mock.patch.object(WORKER, "WATCH_GAP", DAY):
                WORKER.watch(self.home, self.uid)
                self.go(path)
                [held] = [h for h in self.held() if "." not in h]
                self.watched = False
                if somebody:
                    process = self.process(cwd=self.archives / ".removing" / held)
                    self.tidy(1)
                    shutil.rmtree(process)
                while self.held():
                    done = self.tidy(1 if looked else 4)
            self.assertEqual(done, {outcome: 1}, (somebody, looked))
            self.assertEqual(path.exists(), outcome == "restored")
            self.tearDown(), self.doCleanups(), self.setUp()

    def test_an_unreadable_state_file_keeps_its_archive(self):
        path = self.finished("feature")
        self.go(path)
        [state] = self.archives.glob(".removing/*.json")
        state.write_text("{")
        os.utime(self.archived()[0], (1, 1))
        self.assertEqual(self.tidy(), {"stranded": 1})
        self.assertEqual(len(self.archived()), 1)

    def test_when_git_refuses_the_deletion_it_goes_back(self):
        path = self.finished("feature")
        self.go(path)
        real = WORKER.git
        with mock.patch.object(WORKER, "git", lambda home, repo, *a, **o: None if a[:2] == ("worktree", "remove")
                               else real(home, repo, *a, **o)):
            self.assertEqual(self.tidy(4), {"restored": 1})
        self.assert_back(path)

    def test_moved_back_by_hand_after_the_decision_it_is_live_again(self):
        path = self.cut_short(lambda held: None)
        [held] = [h for h in self.held() if "." not in h]
        (self.archives / ".removing" / held).rename(path)
        self.git(self.repo, "worktree", "repair", str(path))
        (path / "src/code").write_text("new work\n")
        self.git(path, "add", "src/code")
        self.assertEqual(self.tidy(), {"restored": 1})
        self.assertEqual(self.git(path, "status", "--porcelain"), b"M  src/code\n")

    def test_a_damaged_or_missing_archive_stops_the_deletion(self):
        for damage in (lambda a: a.write_bytes(a.read_bytes()[:-1] + b"x"), lambda a: a.unlink()):
            path = self.finished("feature")
            self.go(path)
            damage(self.archived()[0])
            outcome = self.tidy(4)
            self.assertEqual(outcome, {"restored": 1})
            self.assertTrue(path.exists())
            self.tearDown(), self.doCleanups(), self.setUp()

    def test_an_archive_still_needed_never_expires(self):
        path = self.finished("feature")
        self.go(path)
        os.utime(self.archived()[0], (1, 1))
        self.assertEqual(self.tidy(1), {"held": 1})
        self.assertEqual(len(self.archived()), 1)
        self.assertFalse(path.exists())

    def test_no_journal_no_removal_and_a_torn_line_spoils_only_itself(self):
        path = self.finished("feature")
        self.archives.mkdir(parents=True)
        (self.archives / "removals.jsonl").touch(0o400)
        self.assertEqual(self.go(path)["status"], "skipped")
        self.assert_back(path)
        (self.archives / "removals.jsonl").unlink()
        self.assertEqual(self.go(path), {"status": "held"})
        with (self.archives / "removals.jsonl").open("a") as log:
            log.write('{"outcome": "remo')
        self.assertEqual(self.tidy(4), {"finished": 1})
        self.assertEqual(self.restore(path).returncode, 0)
        self.assert_back(path)

    def test_a_folder_its_owner_cannot_empty_is_left_alone(self):
        path = self.finished("feature")
        folder = path / ".scratch/module"
        folder.mkdir()
        (folder / "go.mod").touch()
        folder.chmod(0o555)
        self.addCleanup(lambda: [f.chmod(0o755) for f in self.base.rglob("module")])
        self.assertEqual(self.listing()["kept"], {"archive": 1})

    def test_a_restore_cut_short_can_be_run_again(self):
        for after_deleting in (False, True):
            path = self.cut_short(self.partly) if after_deleting else self.finished("feature")
            if not after_deleting:
                self.gone(path)
            # It dies while unpacking: a tar that kills whoever runs it.
            tools = self.base / "tools"
            tools.mkdir()
            (tools / "tar").write_text("#!/bin/sh\nkill -9 $PPID\n")
            (tools / "tar").chmod(0o755)
            with mock.patch.dict(self.environment, PATH=f"{tools}:/usr/bin:/bin"):
                self.assertNotEqual(self.restore(path).returncode, 0)
            self.assertFalse(path.exists(), "nothing that looks finished")
            self.assertEqual(self.tidy(), {})
            back = self.restore(path)
            self.assertEqual(back.returncode, 0, back.stderr)
            self.assert_back(path)
            self.assertEqual(self.git(path, "branch", "--show-current"), b"feature\n")
            self.tearDown(), self.doCleanups(), self.setUp()

    def test_a_restore_cut_short_and_cleared_away_by_hand_can_be_run_again(self):
        path = self.finished("feature")
        self.gone(path)
        # A name that is not text, elsewhere in the repository, is no obstacle either.
        self.git(self.repo, "worktree", "add", "-q", "--detach", os.fsdecode(bytes(self.home) + b"/caf\xe9"))
        tools = self.base / "tools"
        tools.mkdir()
        (tools / "tar").write_text("#!/bin/sh\nkill -9 $PPID\n")
        (tools / "tar").chmod(0o755)
        with mock.patch.dict(self.environment, PATH=f"{tools}:/usr/bin:/bin"):
            self.assertEqual(self.restore(path).returncode, -9)
        shutil.rmtree(self.archives / ".restoring")
        back = self.restore(path)
        self.assertEqual(back.returncode, 0, back.stderr)
        self.assert_back(path)

    def test_a_restore_killed_after_its_move_is_unlocked_by_the_next_run(self):
        # Before the unlock, or already before Git has written down the new place.
        for noted in (True, False):
            path = self.finished("feature")
            self.gone(path)
            tools = self.base / "tools"
            tools.mkdir()
            (tools / "git").write_text(
                '#!/bin/sh\ncase "$*" in *"worktree unlock -- /"*/feature) kill -9 $PPID; exit 1;; esac\nexec /usr/bin/git "$@"\n')
            (tools / "git").chmod(0o755)
            with mock.patch.dict(self.environment, PATH=f"{tools}:/usr/bin:/bin"):
                self.assertNotEqual(self.restore(path).returncode, 0)
            self.assertTrue(path.exists())
            if not noted:
                [held] = {Path(row["held"]).name for row in self.journal()}
                (self.admin(path) / "gitdir").write_text(f"{self.archives}/.restoring/{held}/.git\n")
            self.tidy()
            self.assert_back(path)
            self.tearDown(), self.doCleanups(), self.setUp()

    def test_moved_back_by_hand_with_no_word_to_git_it_is_live_again(self):
        path = self.cut_short(lambda held: None)
        [held] = [h for h in self.held() if "." not in h]
        (self.archives / ".removing" / held).rename(path)
        self.assertEqual(self.tidy(), {"restored": 1})
        self.assert_back(path)

    def test_removed_by_its_owner_while_held_it_is_done_with(self):
        for remove in (lambda held: self.git(self.repo, "worktree", "remove", "-f", "-f", str(held)), shutil.rmtree):
            path = self.finished("feature")
            self.go(path)
            [held] = [h for h in self.held() if "." not in h]
            remove(self.archives / ".removing" / held)
            # With Git's record gone too it is done with; without, somebody may only have moved the folder.
            self.assertEqual(self.tidy(), {"stranded": 1} if remove is shutil.rmtree else {"finished": 1})
            self.assertEqual(self.restore(path).returncode, 0)
            self.assert_back(path)
            self.assertEqual(self.git(path, "branch", "--show-current"), b"feature\n")
            # A record whose folder is gone stays, locked: only its owner knows whether it was moved.
            kept = self.git(self.repo, "worktree", "list", "--porcelain").count(b"\nlocked")
            self.assertEqual(kept, remove is shutil.rmtree)
            self.tearDown(), self.doCleanups(), self.setUp()

    def test_moved_by_hand_to_another_name_it_keeps_git_s_record(self):
        path = self.finished("feature")
        self.go(path)
        [held] = [h for h in self.held() if "." not in h]
        elsewhere = self.home / "elsewhere"
        (self.archives / ".removing" / held).rename(elsewhere)
        for days in (0, 4):
            self.assertEqual(self.tidy(days), {"stranded": 1})
            self.assertEqual(self.git(elsewhere, "status", "--porcelain"), b"")
        (elsewhere / "src/code").write_text("staged\n")
        self.git(elsewhere, "add", "src/code")
        self.assertEqual(self.restore(path).returncode, 0)
        self.assertEqual(self.git(elsewhere, "status", "--porcelain"), b"M  src/code\n", "both are whole")
        # What is only staged there outlives a prune, too.
        (elsewhere / "src/code").write_text("then overwritten\n")
        (self.admin(elsewhere) / "gitdir").write_text(f"{self.archives}/.removing/{held}/.git\n")
        self.git(self.repo, "worktree", "prune", "--expire=now")
        self.git(self.repo, "gc", "-q", "--prune=now")
        self.assertEqual(self.git(elsewhere, "show", ":src/code"), b"staged\n")
        self.assertEqual(self.git(path, "status", "--porcelain"), b"")

    def test_moved_by_hand_after_the_decision_it_keeps_git_s_record(self):
        self.cut_short(lambda held: None)
        [held] = [h for h in self.held() if "." not in h]
        elsewhere = self.home / "elsewhere"
        (self.archives / ".removing" / held).rename(elsewhere)
        (elsewhere / "plan").write_text("staged only\n")
        self.git(elsewhere, "add", "plan")
        (elsewhere / "plan").write_text("then overwritten\n")
        (self.admin(elsewhere) / "gitdir").write_text(f"{self.archives}/.removing/{held}/.git\n")
        self.assertEqual(self.tidy(), {"finished": 1})
        self.git(self.repo, "worktree", "prune", "--expire=now")
        self.git(self.repo, "gc", "-q", "--prune=now")
        self.assertEqual(self.git(elsewhere, "show", ":plan"), b"staged only\n")

    def test_restoring_never_takes_another_worktree_s_place(self):
        path = self.finished("feature")
        self.gone(path)
        self.git(self.repo, "worktree", "add", "-q", "-b", "second", str(path))
        path.rename(self.home / "second")
        self.assertIn("still has another worktree", self.restore(path).stderr)
        self.assertEqual(self.git(self.home / "second", "status", "--porcelain"), b"")

    def test_restoring_keeps_what_was_only_staged_in_what_it_sets_aside(self):
        path = self.cut_short(self.partly)
        [held] = [h for h in self.held() if "." not in h]
        folder = self.archives / ".removing" / held
        (folder / ".git").write_text(f"gitdir: {self.repo}/.git/worktrees/feature\n")
        (folder / "plan").write_text("staged only\n")
        self.git(folder, "add", "plan")
        (folder / "plan").write_text("then overwritten\n")
        self.assertEqual(self.tidy(), {"stranded": 1})
        self.assertEqual(self.restore(path).returncode, 0)
        [aside] = (self.archives / ".left").iterdir()
        self.git(self.repo, "gc", "-q", "--prune=now")
        self.assertEqual(self.git(aside, "show", ":plan"), b"staged only\n")
        self.assertEqual(self.git(path, "branch", "--show-current"), b"feature\n")

    def test_a_restore_killed_while_it_sets_that_aside_can_be_run_again(self):
        path = self.cut_short(self.partly)
        [held] = [h for h in self.held() if "." not in h]
        folder = self.archives / ".removing" / held
        (folder / ".git").write_text(f"gitdir: {self.repo}/.git/worktrees/feature\n")
        (folder / "plan").write_text("staged only\n")
        self.git(folder, "add", "plan")
        (folder / "plan").write_text("then overwritten\n")
        tools = self.base / "tools"
        tools.mkdir()
        (tools / "git").write_text(
            '#!/bin/sh\ncase "$*" in *"worktree repair"*) kill -9 $PPID; exit 1;; esac\nexec /usr/bin/git "$@"\n')
        (tools / "git").chmod(0o755)
        with mock.patch.dict(self.environment, PATH=f"{tools}:/usr/bin:/bin"):
            self.assertNotEqual(self.restore(path).returncode, 0)
        self.assertFalse(folder.exists())
        self.git(self.repo, "worktree", "prune", "--expire=now")
        self.tidy()  # the hourly run comes before the next try
        self.git(self.repo, "worktree", "prune", "--expire=now")
        self.git(self.repo, "gc", "-q", "--prune=now")
        self.assertEqual(self.restore(path).returncode, 0)
        [aside] = (self.archives / ".left").iterdir()
        self.assertEqual(self.git(aside, "show", ":plan"), b"staged only\n")
        self.assertIn(f"worktree {aside}\n".encode(), self.git(self.repo, "worktree", "list", "--porcelain"))
        self.assertEqual(self.git(path, "branch", "--show-current"), b"feature\n")

    def test_somebody_s_own_lock_with_the_same_words_stays(self):
        self.gone(self.finished("feature"))
        path, other = self.worktree("mine"), self.worktree("other")
        again = self.home / "feature"
        self.git(self.repo, "worktree", "add", "-q", "--detach", str(again), "main")
        for mine in (path, again):
            self.git(self.repo, "worktree", "lock", "--reason", "being restored", str(mine))
        # Nor when a restore was cut short and something else is in its place since.
        name = Path(self.journal()[-1]["held"]).name
        self.git(self.repo, "worktree", "lock", "--reason", WORKER.RESTORING + name, str(other))
        self.tidy()
        for mine in (path, again):
            self.assertTrue((self.admin(mine) / "locked").exists())

    def test_put_back_or_moved_it_rests_for_the_idle_time(self):
        path = self.finished("feature")
        [candidate] = self.list()
        with mock.patch.object(WORKER, "recheck", side_effect=WORKER.NotIdle("busy")):
            self.assertEqual(self.remove(candidate["token"])["status"], "skipped")
        self.assertEqual(self.listing()["kept"], {"recent": 1})
        self.later += 8 * DAY
        self.assertEqual(len(self.list()), 1)
        # Its owner moves it: no file and no reflog says so, only Git's note of its place.
        moved = self.home / "moved"
        self.git(self.repo, "worktree", "move", str(path), str(moved))
        os.utime(self.admin(moved) / "gitdir", (self.later - DAY, self.later - DAY))
        self.assertEqual(self.listing()["kept"], {"recent": 1})

    def test_a_mention_while_it_is_being_moved_counts(self):
        path = self.finished("feature")
        [candidate] = self.list()
        real, calls = WORKER.claims, []

        def then_named(*args):
            answer = real(*args)
            calls.append(1)
            if len(calls) == 2:  # the records have been read for the last time
                self.session({"type": "assistant", "message": "cd feature"}, when=self.later)
            return answer

        with mock.patch.object(WORKER, "claims", then_named):
            self.later = int(self.later) + 1  # these records are dated to the second
            self.assertEqual(self.remove(candidate["token"]), {"status": "held"})
        self.assertEqual(self.tidy(4), {"restored": 1})
        self.assertTrue(path.exists())

    def test_a_worktree_named_like_a_build_folder_is_in_use_like_any_other(self):
        path = self.finished("target")
        (self.process() / "cmdline").write_bytes(b"python3\0target/serve.py\0")
        self.assertEqual(self.listing()["kept"], {"busy": 1})
        self.assertTrue(path.exists())

    def test_the_final_question_about_pull_requests_comes_before_the_move(self):
        self.finished("feature")
        self.pulls.append(("upper", "f" * 40))
        self.containing = ["open"]
        [candidate] = self.list()
        with mock.patch.object(WORKER, "archive_ignored", side_effect=AssertionError("archived first")):
            self.assertEqual(self.remove(candidate["token"]), {"status": "skipped", "reason": "open-pr"})

    def test_one_bad_build_record_does_not_stop_the_rest(self):
        folder = self.archives / ".builds"
        folder.mkdir(parents=True)
        (folder / "x").mkdir()
        (folder / "x.json").write_text(json.dumps({"id": "x", "state": "moving", "held": str(folder / "x")}))
        self.assertEqual(self.tidy(), {"stranded": 1})

    def test_restoring_waits_for_the_cleaner(self):
        path = self.finished("feature")
        self.go(path)
        with WORKER.cleanup_lock(self.home):
            self.assertIn("cleaner is running", self.restore(path).stderr)
        self.assertEqual(self.restore(path).returncode, 0)

    def test_a_wrong_clock_expires_and_deletes_nothing(self):
        path = self.finished("feature")
        self.go(path)
        os.utime(self.archived()[0], (1, 1))
        with mock.patch.object(self, "date", lambda: time.time() - DAY), self.assertRaises(WORKER.Incomplete):
            self.tidy(4)
        self.assertEqual((len(self.archived()), len(self.held())), (1, 3))
        self.assertFalse(path.exists())

    def test_tidy_leaves_what_it_does_not_know(self):
        folder = self.archives / ".removing"
        folder.mkdir(parents=True)
        (folder / "mystery").mkdir()
        victim = self.home / "victim"
        victim.mkdir()
        (folder / "x.json").write_text(json.dumps({
            "id": "x", "state": "moving", "held": str(victim), "worktree": str(self.home / "taken"), "inode": 1,
            "repository": str(self.repo), "commit": "0" * 40, "admin": "/nowhere"}))
        self.assertEqual(self.tidy(), {"stranded": 2})
        self.assertTrue(victim.exists() and (folder / "mystery").exists())


class CommandLineTests(Fixture):
    def test_doing_nothing_is_the_default_and_removing_takes_a_token(self):
        for argv in (["worker"], ["worker", "--remove", "x"], ["worker", "--retire"], ["worker", "--list", "--tidy"]):
            with self.subTest(argv), mock.patch.object(WORKER.sys, "argv", argv), \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                WORKER.main()


def stat_is_file(fd):
    import stat as st
    return st.S_ISREG(os.fstat(fd).st_mode)


if __name__ == "__main__":
    unittest.main(buffer=True)
