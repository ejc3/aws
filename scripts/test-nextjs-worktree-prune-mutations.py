#!/usr/bin/env python3
"""Take each safety check out of the cleanup worker, one at a time, and require a test to fail.

Without this, a check could be deleted, or never have worked, with every test still green.
Each row: what is taken out, the edits that do it, and the conditions (lower case) or test
names (test_...) that must notice. A row whose text is no longer in the worker fails too.
"""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
WORKER = HERE / "nextjs-worktree-prune.py"
TESTS = HERE / "test-nextjs-worktree-prune.py"


def gone(reason):
    return (f'raise NotIdle("{reason}")', "pass")


ROWS = [
    ("commit on GitHub", [gone("unpushed")], "a_branch_deleted_on_github"),
    ("GitHub itself, not local refs", [("self.tips = frozenset(self.refs.values())",
      'self.tips = frozenset(os.fsdecode(git(home, home / "app", "for-each-ref", "--format=%(objectname)")).split())')],
     "test_a_stale_local_ref_is_not_evidence"),
    ("a missing object proves nothing", [('if git(home, repo, "cat-file", "-e", commit + "^{commit}") is None:', "if False:")],
     "test_a_missing_commit_object_proves_nothing"),
    ("open pull request", [gone("open-pr")], "an_open_pull_request_by_branch"),
    ("open pull request by contents", [("and reached(self.home, tree.repo, [tree.head], opened)", "and False")],
     "an_open_pull_request_that_has_its_commit"),
    ("stash", [gone("stashed")], "a_stash"),
    ("unfinished operation", [("for name in (*OPERATIONS, \"modules\")", "for name in ()")], "an_unfinished_merge"),
    ("Git lock", [('or any(admin.glob("*.lock"))\n            or any(os', "or any(os"),
                  ('                or any(admin.glob("*.lock"))):', "):")], "a_git_lock"),
    ("private refs", [("private.is_dir() and any(", "False and any(")], "a_private_ref"),
    ("worktree lock", [('if {"bare", "locked", "prunable"} & record.keys():\n            raise', "if False:\n            raise"),
                       (gone("locked")[0] + "\n    # Submodules", "pass\n    # Submodules"),
                       ('("claude-interactive", "locked", *OPERATIONS)', "OPERATIONS"),
                       ('or {"locked", "prunable"} & record.keys() or os', "or os")], "a_worktree_lock"),
    ("interactive marker", [gone("marker"), ('("claude-interactive", "locked", *OPERATIONS)', '("locked", *OPERATIONS)')],
     "an_interactive_marker"),
    ("uncommitted files", [('raise NotIdle("dirty")\n        ignored.append', "continue\n        ignored.append")],
     "an_edited_file an_untracked_file a_staged_change"),
    ("hidden edits", [('raise NotIdle("dirty")\n    return ignored', "pass\n    return ignored")], "an_edit_git_status_hides"),
    ("working directory", [('links = (proc / "cwd", ', "links = (")], "a_process_working_in_it"),
    ("executable", [('proc / "exe", ', "")], "a_process_running_from_it"),
    ("open files", [(", *(Path(e.path) for e in descriptors))", ")")], "a_process_with_a_file_open"),
    ("mapped files", [("use(os.fsdecode(fields[5]), mounts)", "pass")], "a_process_mapping_a_file"),
    ("command line", [("active.add(name)", "pass")], "a_process_given_its_path"),
    ("container mount", [("if seen and seen != home:", "if False:")], "a_container_that_mounts_it"),
    ("another mount namespace", [("mounts = foreign[theirs]", "pass")], "a_sandbox_that_sees_home_elsewhere"),
    ("mount inside", [("reserved.add(path)\n    try:\n        namespace", "pass\n    try:\n        namespace")], "a_mount_inside_it"),
    ("published site", [("if under(path, home):\n                    reserved.add(path)", "if False:\n                    pass")],
     "a_published_site"),
    ("link into it", [("any(under(target, tree.path) and place != tree.path for place, target in self.links)", "False")],
     "a_link_into_it_from_another_checkout"),
    ("Claude records", [('SESSION_ROOTS = (".claude/projects", ', "SESSION_ROOTS = (")], "a_claude_command_naming_it"),
    ("Codex records", [('".codex/sessions", ', "")], "a_codex_command_naming_it"),
    ("other agents' stores", [("else listed).update(", "else set()).update(")], "a_conversation_database_naming_it"),
    ("cron jobs", [("found |= named_in(crontab, names)", "pass")], "a_cron_job_naming_it"),
    ("services", [('CLAIM_FILES = (".config/systemd/user", ', "CLAIM_FILES = (")], "a_service_naming_it"),
    ("session folders", [("if any(under(f, t.path) for f in folders)", "if False")], "a_session_folder_in_it"),
    ("clock before expiry", [("        check_clock(run(", "        bool(run("), ("rate_limit\"]) or b\"\")", "rate_limit\"]))")],
     "test_a_wrong_clock_expires_no_archive"),
    ("undated records", [("stamp = changed.get(Path(hit), since)", "stamp = 0")], "test_a_record_with_no_date_or_no_sense_is_a_claim"),
    ("unreadable records", [("if os.path.lexists(files[0]):\n            raise", "if False:\n            raise")],
     "test_an_unreadable_record_stops_the_listing"),
    ("Git idle time", [('raise NotIdle("recent")', "pass"), ("if cutoff_ns is not None and written", "if False and written")],
     "test_recent_use_by_git_or_a_recent_file_keeps_it"),
    ("file idle time", [("if cutoff_ns is not None and written", "if False and written")],
     "test_recent_use_by_git_or_a_recent_file_keeps_it"),
    ("times set back", [("written = max(written, info.st_ctime_ns)", "pass")], "test_recent_use_by_git_or_a_recent_file_keeps_it"),
    ("least idle time", [("max(idle, RETIRE_IDLE_SECONDS)", "idle")], "test_a_caller_cannot_ask_for_less_than_a_week"),
    ("clock", [("if abs(there - time.time()) > CLOCK_SKEW:", "if False:")], "test_a_wrong_clock_stops_everything"),
    ("known folders", [("or not known_place(self.home, repo, path)", "")], "test_only_known_places_and_plain_names"),
    ("under home", [("if not under(path, self.home) or not known_place(self.home, repo, path):", "if False:")],
     "test_only_known_places_and_plain_names"),
    ("symbolic link", [("and info.st_dev == device and path.resolve(strict=True) == path)", "and True)"),
                       ("info = path.lstat()\n        return (stat", "info = path.stat()\n        return (stat"),
                       (".resolve(strict=True) != gitfile:", ".resolve(strict=True) != gitfile.resolve():"),
                       ("os.O_NOFOLLOW | ", "")],
     "test_a_symbolic_link_in_its_place_is_never_followed"),
    ("default branch", [gone("default")], "test_the_default_branch_and_the_main_checkout_are_never_candidates"),
    ("lazy clones", [gone("repository")], "test_a_lazily_fetched_clone_or_another_host_is_left_alone"),
    ("repository inside", [('                raise NotIdle("nested")\n            entries', "                pass\n            entries"),
                           ('if ".git" in dirs or ".git" in files:', "if False:")],
     "a_repository_in_its_ignored_files a_repository_in_its_build_output"),
    ("worktree inside", [('raise NotIdle("nested")\n        if (protected', "pass\n        if (protected"),
                         ('                raise NotIdle("nested")\n            entries', "                pass\n            entries"),
                         ('if ".git" in dirs or ".git" in files:', "if False:")], "another_worktree_inside_it"),
    ("owner and disk", [('if info.st_dev != device or info.st_uid != uid:\n                raise NotIdle("identity")', "if False:\n                pass")],
     "test_another_owner_or_disk_inside_it_keeps_it"),
    ("unreadable folder", [('def fail(error):\n        raise NotIdle("unknown") from error', "def fail(error):\n        pass"),
                           ('def fail(error):\n        raise NotIdle("archive") from error', "def fail(error):\n        pass")],
     "a_folder_that_cannot_be_read"),
    ("GitHub silent", [('if self.default not in self.refs:\n            raise NotIdle("remote")', "if False:\n            pass"),
                       ('if raw is None:\n            raise NotIdle("remote")\n        self.refs', "raw = raw or b''\n        self.refs"),
                       ("[remote.refs[remote.default]]", "[]"), (gone("unpushed"))], "github_not_answering"),
    ("the last check", [("        recheck(scan, tree, held, root, ignored, before)\n    except", "        pass\n    except")],
     "an_edited_file a_process_working_in_it a_file_from_the_future_or_a_recent_write an_open_pull_request_by_branch"),
    ("asking GitHub again", [("    scan.remotes.clear()\n", "")], "an_open_pull_request_by_branch"),
    ("comparing with what was archived", [('if after != before:\n        raise NotIdle("touched")', "if False:\n        pass")],
     "a_file_from_the_future_or_a_recent_write"),
    ("the second look for processes", [("shows up in a second.\n    unused()", "shows up in a second.")],
     "test_a_process_that_appears_between_the_two_last_looks_keeps_it"),
    ("its place taken", [('{"locked", "prunable"} & record.keys() or os.path.lexists(tree.path)):', '{"locked", "prunable"} & record.keys()):')],
     "test_a_folder_made_in_its_place_is_never_overwritten"),
    ("reading the archive back", [('if "MANIFEST.json" not in seen or any(seen.get(k) != v for k, v in expected.items()):', "if False:")],
     "test_an_archive_that_does_not_read_back_keeps_the_worktree"),
    ("the archive's trailer", [("while unzipped.read(1 << 20):", "while False:")], "test_a_damaged_archive_keeps_the_worktree"),
    ("proof it is build output", [("return not held or bool(held & BUILD_SIGNS[name])", "return True")],
     "test_a_folder_named_like_build_output_without_its_tool_s_file_is_archived"),
    ("one archive's size", [("> ARCHIVE_LIMIT:\n            raise NotIdle", "> 1 << 60:\n            raise NotIdle")],
     "test_over_a_size_bound_it_stays"),
    ("all archives' size", [(" or archive_bytes(home) + size > ARCHIVE_TOTAL", "")], "test_over_a_size_bound_it_stays"),
    ("commits only the reflog has", [("        if pack:\n            extras", "        if False:\n            extras")],
     "test_commits_only_its_reflog_names_come_back_too"),
    ("the cleaners' lock", [("fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)", "pass")],
     "test_another_cleaner_running_or_holding_the_lock_stops_this_one"),
    ("another cleaner running", [("if all(word in argv for word in OTHER_CLEANER):", "if False:")],
     "test_another_cleaner_running_or_holding_the_lock_stops_this_one"),
    ("a write to a half-deleted worktree", [('or written_since(held, state["decided"])', "")],
     "test_a_half_deleted_worktree_somebody_wrote_to_is_left"),
    ("tidy only what this job holds", [('if held != folder / entry.removesuffix(".json"):', "if False:"),
                                       ('or inode(held)[1] != state["inode"]', "")], "test_tidy_leaves_what_it_does_not_know"),
]


def survives(row):
    """None when a test notices the missing check, else what went wrong."""
    label, edits, watchers = row
    source = WORKER.read_text()
    for old, new in edits:
        if old not in source:
            return f"{label}: this text is not in the worker any more: {old!r}"
        source = source.replace(old, new)
    names = watchers.split()
    conditions = [n for n in names if not n.startswith("test_")]
    with tempfile.TemporaryDirectory() as folder:
        mutant = Path(folder, "worker.py")
        mutant.write_text(source)
        compile(source, str(mutant), "exec")
        # The worker must still work without the check, or a crash would pass for a test that noticed.
        for name in ("a finished worktree still goes", *(conditions or names)):
            whole = " " in name
            command = [sys.executable, "-S", "-B", str(TESTS), *(
                ["-k", name] if name.startswith("test_") else
                ["ConditionTests.test_unchanged_it_goes"] if whole else ["ConditionTests"])]
            run = subprocess.run(command, env={**os.environ, "PRUNE_WORKER": str(mutant),
                                               "PRUNE_CONDITIONS": name if conditions and not whole else ""},
                                 capture_output=True, text=True, timeout=300)
            if whole and run.returncode:
                return f"{label}: the worker no longer works at all without it, which proves nothing"
            if not whole and "\nFAILED" not in run.stderr:
                return f"{label}: every test still passes without it ({name})"
    return None


def main():
    with ThreadPoolExecutor(int(os.environ.get("PRUNE_MUTATION_JOBS", os.cpu_count() or 2))) as pool:
        problems = [p for p in pool.map(survives, ROWS) if p]
    print("\n".join(problems) or f"{len(ROWS)} checks, each noticed when taken out")
    return bool(problems)


if __name__ == "__main__":
    sys.exit(main())
