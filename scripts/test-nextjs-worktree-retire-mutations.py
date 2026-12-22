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
WORKER = HERE / "nextjs-worktree-retire.py"
TESTS = HERE / "test-nextjs-worktree-retire.py"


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
    ("borrowed objects", [('"shallow", "objects/info/alternates")', '"shallow")')], "test_a_fork_or_a_clone_that_borrows_history_is_left_alone"),
    ("Git could not tell", [("if landed is None or waiting is None:", "if False:")], "test_a_missing_commit_object_proves_nothing"),
    ("open pull request by contents", [("        if waiting:", "        if False:")],
     "an_open_pull_request_that_has_its_commit"),
    ("open pull request never fetched", [("if final and opened - present(self.home, tree.repo, opened):", "if False:")],
     "test_an_open_pull_request_this_clone_never_fetched"),
    ("fork", [('if info != b"false\\n":', "if False:")], "test_a_fork_or_a_clone_that_borrows_history_is_left_alone"),
    ("shallow clone", [('("info/grafts", "shallow", ', '("info/grafts", ')], "test_a_fork_or_a_clone_that_borrows_history_is_left_alone"),
    ("stash", [gone("stashed")], "a_stash"),
    ("unfinished operation", [('for name in (*OPERATIONS, "modules")', "for name in ()"),
                              ('("claude-interactive", "locked", *OPERATIONS)', '("claude-interactive", "locked")')],
     "an_unfinished_merge"),
    ("Git lock", [('or any(admin.glob("*.lock"))\n            or any(os', "or any(os"),
                  ('                or any(admin.glob("*.lock"))):', "):")], "a_git_lock"),
    ("private refs", [("private.is_dir() and any(", "False and any(")], "a_private_ref"),
    ("worktree lock", [('if {"bare", "locked", "prunable"} & record.keys():\n            raise', "if False:\n            raise"),
                       (gone("locked")[0] + "\n    if os", "pass\n    if os"),
                       ('("claude-interactive", "locked", *OPERATIONS)', '("claude-interactive", *OPERATIONS)')], "a_worktree_lock"),
    ("settings of its own", [('raise NotIdle("repository")  # it can point', "pass  # it can point")], "a_setting_of_its_own"),
    ("the watch", [('None if self.watched(tree) else "watched"', "None")],
     "test_a_reboot_does_not_make_a_worktree_look_unused test_a_worktree_nobody_has_watched_stays"),
    ("how long it was watched", [("since is not None and since <= self.cutoff", "since is not None")],
     "test_a_reboot_does_not_make_a_worktree_look_unused"),
    ("the watch sees processes", [(" for p in paths if not protected(p, in_use)}", " for p in paths}")],
     "test_a_reboot_does_not_make_a_worktree_look_unused"),
    ("GitHub out of reach is no reason", [("    clock_agrees(home)  # raises", "    if not clock_agrees(home): raise Incomplete(CLOCK_WRONG)  # raises")],
     "test_github_out_of_reach_does_not_start_the_watch_again"),
    ("a process that is still there", [("error.errno == errno.EINVAL and exited(proc, entry.inode())", "error.errno == errno.EINVAL")],
     "test_a_process_that_exits_during_the_look_does_not_stop_it"),
    ("a process that has exited", [("error.errno == errno.EINVAL and exited(proc, entry.inode())", "False")],
     "test_a_process_that_exits_during_the_look_does_not_stop_it"),
    ("what a group may open", [("info.st_mode & 0o070 and", "False and")],
     "test_what_is_closed_to_the_account_does_not_stop_the_listing"),
    ("a record too long to read", [("lambda name: found.update({name} & names)", "lambda name: None")],
     "test_a_record_larger_than_the_limit_is_read_line_by_line"),
    ("what an access list may open", [('or "system.posix_acl_access" in os.listxattr(path)', "")],
     "test_what_is_closed_to_the_account_does_not_stop_the_listing"),
    ("a snapshot's own date", [('own = entry["snapshot"] if entry["type"] == "file-history-snapshot" else entry', "own = entry")],
     "test_a_snapshot_has_the_date_inside_it"),
    ("one line past the limit", [("                if len(out) > limit:", "                if len(out) > limit and not each:")],
     "test_a_record_larger_than_the_limit_is_read_line_by_line"),
    ("a missing archive", [('            raise NotIdle("archive") from None', "            raise")],
     "test_a_damaged_or_missing_archive_stops_the_deletion"),
    ("the watch before build output goes", [("if not scan.watched(tree):", "if False:")],
     "test_build_output_waits_for_the_watch_too"),
    ("a gap in the watch", [('if 0 <= wall() - record["at"] <= WATCH_GAP:', 'if 0 <= wall() - record["at"]:')],
     "test_a_watch_with_a_gap_or_a_wrong_clock_starts_again"),
    ("a failed look", [("    forget_watch(home)  # a look", "    # a look")], "test_a_look_that_fails_starts_the_watch_again"),
    ("a look beside another cleaner", [("paths, alone=False)", "paths)")], "test_a_look_that_fails_starts_the_watch_again"),
    ("the watch while it is held", [("if since is None or since > state", "if False and since > state")],
     "test_somebody_in_it_while_it_is_held_puts_it_back_after_a_reboot_too"),
    ("a look while it is held", [('since > state["since"]:', "False:")],
     "test_somebody_in_it_while_it_is_held_puts_it_back_after_a_reboot_too"),
    ("a write during the last look", [("for last in (False, True):", "for last in (False,):")],
     "test_a_write_during_the_last_look_at_the_processes_puts_it_back"),
    ("somebody's own lock", [('places.get(reason.removeprefix(RESTORING))', 'Path(record["worktree"])'), ("reason.startswith(RESTORING)", 'reason.startswith("being")')],
     "test_somebody_s_own_lock_with_the_same_words_stays"),
    ("something else in a restore's place", [("== reason\n", "\n")], "test_somebody_s_own_lock_with_the_same_words_stays"),
    ("a record whose folder is gone is locked", [('                git(home, state["repository"], "worktree", "lock", "--", str(held))\n', "")],
     "test_moved_by_hand_after_the_decision_it_keeps_git_s_record"),
    ("restore: a new place each time", [('f"{held.name}-{time.time_ns()}"\nbuilding', 'f"{held.name}-0"\nbuilding')],
     "test_a_restore_cut_short_and_cleared_away_by_hand_can_be_run_again"),
    ("the held name is watched from the move", [("{**quiet, str(held): scan.started}", "quiet")],
     "test_somebody_in_it_while_it_is_held_puts_it_back_after_a_reboot_too"),
    ("restore: a moved folder's record stays locked", [("    left = here / \".left\"\n",
      "    left = here / \".left\"\n    os.path.lexists(folder) or quiet(\"worktree\", \"unlock\", \"--\", str(folder))\n")],
     "test_moved_by_hand_to_another_name_it_keeps_git_s_record"),
    ("restore: locked while it is set aside", [('git("worktree", "lock", "--", str(folder), check=True)', "pass")],
     "test_a_restore_killed_while_it_sets_that_aside_can_be_run_again"),
    ("restore: what an earlier one set aside", [('asides = left.glob(folder.name + "-*")', "asides = []")],
     "test_a_restore_killed_while_it_sets_that_aside_can_be_run_again"),
    ("a watch noted in the future", [('if 0 <= wall() - record["at"] <= WATCH_GAP:', 'if wall() - record["at"] <= WATCH_GAP:')],
     "test_a_watch_with_a_gap_or_a_wrong_clock_starts_again"),
    ("the watch's clock", [("    clock_agrees(home)  # raises", "    # raises")],
     "test_a_watch_with_a_gap_or_a_wrong_clock_starts_again"),
    ("interactive marker", [gone("marker"), ('("claude-interactive", "locked", *OPERATIONS)', '("locked", *OPERATIONS)')],
     "an_interactive_marker"),
    ("uncommitted files", [('raise NotIdle("dirty")\n        ignored.append', "continue\n        ignored.append")],
     "an_untracked_file a_staged_change"),
    ("hidden edits", [('raise NotIdle("dirty")\n    return ignored', "pass\n    return ignored")], "an_edit_git_status_hides"),
    ("files that differ in case", [('"-c", "core.ignoreCase=false",', "")], "test_a_file_that_differs_only_in_case"),
    ("comparing with the commit", [('if mode is None or stat.S_ISLNK', "if mode and stat.S_ISLNK"), ("if wanted:", "if False:")],
     "test_the_comparison_with_the_commit_does_not_need_git_status"),
    ("bytes a filter hides", [("if extra or digest.hexdigest() != sha or", "if extra or")],
     "test_bytes_a_filter_hides_from_git_come_back"),
    ("working directory", [('links = (proc / "cwd", ', "links = (")], "a_process_working_in_it"),
    ("executable", [('proc / "exe", ', "")], "a_process_running_from_it"),
    ("open files", [(", *(Path(e.path) for e in descriptors))", ")")], "a_process_with_a_file_open"),
    ("mapped files", [("use(os.fsdecode(fields[5]), mounts)", "pass")], "a_process_mapping_a_file"),
    ("command line", [("active.update(name for name in names if os.fsencode(name.name) in said_there)", "pass")],
     "a_process_given_its_path a_process_started_by_a_relative_path"),
    ("environment", [("environment):\n                            active.add(name)", "environment):\n                            pass")],
     "a_process_told_of_it_by_its_environment"),
    ("sockets", [('(PROC / "net/unix").read_bytes().splitlines()', "()")], "a_socket_in_it"),
    ("second mount", [("active.update(elsewhere)", "pass")], "a_second_mount_of_it"),
    ("container mount", [("if seen and seen != home:", "if False:")], "a_container_that_mounts_it"),
    ("another mount namespace", [("mounts = foreign[theirs]", "pass")], "a_sandbox_that_sees_home_elsewhere"),
    ("mount inside", [("reserved.add(path)\n    try:\n        namespace", "pass\n    try:\n        namespace")], "a_mount_inside_it"),
    ("published site", [("if under(path, home):\n                    reserved.add(path)", "if False:\n                    pass")],
     "a_published_site"),
    ("link into it", [("or any(under(target, path) and place not in (tree.path, *also) for place, target in self.links)", "")],
     "a_link_into_it_from_another_checkout a_link_into_it_from_the_home"),
    ("Claude records", [('SESSION_ROOTS = (".claude/projects", ', "SESSION_ROOTS = (")], "a_claude_command_naming_it"),
    ("words after an escape", [("for text in {data, ESCAPES.sub(b\" \", data)}:", "for text in {data}:"),
                               ('    return "\\n".join(said(entry)).encode("utf-8", "surrogatepass")', "    return json.dumps(entry).encode()")],
     "a_brief_naming_it_on_a_line_of_its_own"),
    ("a person's answers", [('value = value.get("answers") if isinstance(value, dict) else None', "value = None")], "an_answer_naming_it"),
    ("Codex records", [('".codex/sessions", ', "")], "a_codex_command_naming_it"),
    ("other agents' stores", [("listed |= set(", "set(")], "a_conversation_database_naming_it"),
    ("records behind a link", [('raise Incomplete("session records lie behind a symbolic link")', "continue")],
     "test_session_records_behind_a_link_stop_the_listing"),
    ("cron jobs", [("named_in(crontab(home, uid), names)", "set()")], "a_cron_job_naming_it"),
    ("a crontab that cannot be read", [('raise Incomplete("the crontab could not be read")', 'return b""')],
     "test_a_crontab_that_cannot_be_read_is_not_an_empty_one"),
    ("services", [('CLAIM_FILES = (".config/systemd/user", ', "CLAIM_FILES = (")], "a_service_naming_it"),
    ("shell settings", [('".zshrc", ', "")], "a_shell_setting_naming_it"),
    ("scripts", [('".zprofile", ".local/bin", "bin")', '".zprofile")')], "a_script_naming_it"),
    ("session folders", [("if any(under(f, path) for f in folders)", "if False")], "a_session_folder_in_it"),
    ("undated records", [("stamp = changed.get(Path(hit), since)", "stamp = 0")], "test_a_record_with_no_date_or_no_sense_is_a_claim"),
    ("unreadable records", [("if os.path.lexists(files[0]):\n            raise", "if False:\n            raise")],
     "test_an_unreadable_record_stops_the_listing"),
    ("Git idle time", [('raise NotIdle("recent")', "pass")], "test_recent_use_by_git_or_a_recent_file_keeps_it"),
    ("file idle time", [("if cutoff_ns is not None and max(", "if False and max(")],
     "test_recent_use_by_git_or_a_recent_file_keeps_it"),
    ("times set back", [("max(info.st_mtime_ns, changed) >= cutoff_ns", "info.st_mtime_ns >= cutoff_ns")],
     "test_recent_use_by_git_or_a_recent_file_keeps_it"),
    ("the idle time", [("IDLE_SECONDS = 7 *", "IDLE_SECONDS = 1 *")], "test_six_days_are_too_few"),
    ("clock", [("if abs(there - time.time()) > CLOCK_SKEW:", "if False:")],
     "test_a_wrong_clock_stops_everything test_a_wrong_clock_expires_and_deletes_nothing"),
    ("known folders", [("or not known_place(self.home, repo, path)", "")], "test_only_known_places_and_plain_names"),
    ("under home", [("if not under(path, self.home) or not known_place(self.home, repo, path):", "if False:")],
     "test_only_known_places_and_plain_names"),
    ("symbolic link", [("and info.st_dev == device and path.resolve(strict=True) == path)", "and True)"),
                       ("info = path.lstat()\n        return (stat", "info = path.stat()\n        return (stat"),
                       (".resolve(strict=True) != gitfile:", ".resolve(strict=True) != gitfile.resolve():"),
                       ('if git(home, path, "rev-parse", "--show-toplevel") != os.fsencode(path) + b"\\n":', "if False:"),
                       ("os.O_NOFOLLOW | ", "")],
     "test_a_symbolic_link_in_its_place_is_never_followed"),
    ("default branch", [gone("default")], "test_the_default_branch_and_the_main_checkout_are_never_candidates"),
    ("lazy clones", [("if not self.settings[repo]:\n            raise", "if False:\n            raise")],
     "test_a_lazily_fetched_clone_or_another_host_is_left_alone"),
    ("repository inside", [('                raise NotIdle("nested")\n            entries', "                pass\n            entries"),
                           ('raise NotIdle("nested")  # a bare', "pass  # a bare"),
                           ('if ".git" in dirs or ".git" in files:', "if False:")],
     "a_repository_in_its_ignored_files a_repository_in_its_build_output"),
    ("bare repository inside", [('raise NotIdle("nested")  # a bare', "pass  # a bare")], "a_bare_repository_in_its_ignored_files"),
    ("worktree inside", [('raise NotIdle("nested")\n        self.unused', "pass\n        self.unused"),
                         ('                raise NotIdle("nested")\n            entries', "                pass\n            entries"),
                         ('if ".git" in dirs or ".git" in files:', "if False:")], "another_worktree_inside_it"),
    ("owner and disk", [('if info.st_dev != device or info.st_uid != uid:\n                raise NotIdle("identity")', "if False:\n                pass")],
     "test_another_owner_or_disk_inside_it_keeps_it"),
    ("GitHub silent", [('if self.default not in self.refs:\n            raise NotIdle("remote")', "if False:\n            pass"),
                       ('if raw is None:\n            raise NotIdle("remote")\n        self.refs', "raw = raw or b''\n        self.refs"),
                       ("[remote.refs[remote.default]]", "[]"), gone("unpushed")], "github_not_answering"),
    ("the check once it is moved", [("        names = recheck(scan, tree, state, scan.started)", "        names = []")],
     "an_edited_file a_process_working_in_it a_file_from_the_future_or_a_recent_write an_open_pull_request_by_branch"),
    ("the check before deleting", [('        recheck(scan, tree, state, state["since"])\n', "")],
     "an_open_pull_request_by_branch"
     " a_brief_naming_it_on_a_line_of_its_own"),
    ("asking GitHub again", [("    scan.remotes.clear()\n", "")], "an_open_pull_request_by_branch"),
    ("comparing with what was sealed", [('if after != state["seal"]:', "if False:")], "a_file_from_the_future_or_a_recent_write"),
    ("the worktree's own Git files", [('if admin_state(tree.admin, uid, device)[1] != state["admin_digest"]:', "if False:")],
     "test_a_commit_made_and_dropped_at_the_last_moment"),
    ("the second look for processes", [("links=False)\n    scan.unused(tree, held)", "links=False)")],
     "test_a_process_that_appears_between_the_two_last_looks_keeps_it"),
    ("three days", [('wall() - state["since"] >= HOLD_SECONDS', "True")], "a_stash"),
    ("its place taken", [("            if os.path.lexists(path):\n                return False\n            try:", "            try:"),
                         ("os.rename(held, path)\n            except", "shutil.rmtree(path); os.rename(held, path)\n            except"),
                         ("import re\n", "import re\nimport shutil\n")],
     "test_a_folder_made_in_its_place_is_never_overwritten"),
    ("our lock while it is held", [('git(home, repo, "worktree", "lock", "--reason", LOCK_REASON, "--", str(path)) is None', "False")],
     "test_killed_between_a_rename_and_git_s_note_of_it_it_is_put_back"),
    ("repair after a put-back", [('    git(home, state["repository"], "worktree", "repair", "--", str(path))\n', "")],
     "test_killed_while_putting_it_back_the_next_run_repairs_it"),
    ("reading the archive back", [('if "MANIFEST.json" not in seen or any(seen.get(k) != v for k, v in expected.items()):', "if False:")],
     "test_an_archive_that_does_not_read_back_keeps_the_worktree"),
    ("the archive's trailer", [("while unzipped.read(1 << 20):", "while False:")], "test_a_damaged_archive_keeps_the_worktree"),
    ("the archive before deleting", [("        verify_archive(home, uid, device, state)\n        since", "        since")],
     "test_a_damaged_or_missing_archive_stops_the_deletion"),
    ("proof it is build output", [("if not BUILD_SIGNS[name] & set(held):\n            return None", "if False:\n            return None"),
                                  ("extras = [entry for entry in held if not BUILD_OWN", "extras = [entry for entry in () if not BUILD_OWN")],
     "test_a_folder_named_like_build_output_without_its_tool_s_file_is_archived"),
    ("other files among build output", [("extras = [entry for entry in held if not BUILD_OWN", "extras = [entry for entry in () if not BUILD_OWN")],
     "test_somebody_s_file_among_build_output_is_archived test_a_file_that_is_not_the_tool_s_or_is_new_keeps_the_directory"),
    ("one archive's size", [("if (size > ARCHIVE_LIMIT or ", "if (")], "test_over_a_size_bound_it_stays"),
    ("all archives' size", [("or archive_bytes(home) + size > ARCHIVE_TOTAL", "")], "test_over_a_size_bound_it_stays"),
    ("free space", [("or usage.f_bavail * usage.f_frsize < ARCHIVE_SPACE", "")], "test_over_a_size_bound_it_stays"),
    ("commits kept in the clone", [('if git(home, repo, "update-ref", "--stdin", data=orders.encode(), timeout=60) is None:', "if False:"),
                                   ("if not set(objects) <= pins(home, repo, name):", "if False:"),
                                   ('or state["commit"] not in pinned', "")],
     "test_every_commit_it_knew_survives_github_and_gc"),
    ("an archive still needed", [("and name not in needed", "")],
     "test_an_archive_still_needed_never_expires test_an_unreadable_state_file_keeps_its_archive"),
    ("the journal first", [('        journal(home, uid, device, state, "held")\n', "")],
     "test_no_journal_no_removal_and_a_torn_line_spoils_only_itself"),
    ("the cleaners' lock", [("fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)", "pass")],
     "test_another_cleaner_running_or_holding_the_lock_stops_this_one"),
    ("another cleaner running", [("if alone and all(word in argv for word in OTHER_CLEANER):", "if False:")],
     "test_another_cleaner_running_or_holding_the_lock_stops_this_one"),
    ("an addition to a half-deleted worktree", [("if (not set(names) <= had or", "if (")], "test_a_half_deleted_worktree_somebody_added_to_is_left"),
    ("a commit in a half-deleted worktree", [('or admin_state(admin, uid, device)[1] != state["admin_digest"]\n                or protected', "or protected")],
     "test_a_commit_made_in_a_half_deleted_worktree_is_kept"),
    ("rest after a move", [("max((admin / \"gitdir\").lstat().st_mtime_ns, ", "max(0, ")], "test_put_back_or_moved_it_rests_for_the_idle_time"),
    ("a folder nobody can empty", [("if stat.S_ISDIR(info.st_mode) and info.st_mode & 0o700 != 0o700:", "if False:")],
     "test_a_folder_its_owner_cannot_empty_is_left_alone"),
    ("what is said during the move", [("since=scan.started)\n        return", "since=wall() + 2)\n        return")],
     "test_a_mention_while_it_is_being_moved_counts"),
    ("a folder moved by hand", [('(state["held"], state["worktree"], state["admin"])', '(state["held"], state["worktree"])')],
     "test_moved_by_hand_to_another_name_it_keeps_git_s_record"),
    ("the last look", [('if now != state["seal"] or admin_state(tree.admin, uid, device)[1] != state["admin_digest"]:', "if False:")],
     "test_a_write_as_it_is_about_to_go_puts_it_back"),
    ("the last look for processes", [("links=False)\n                scan.unused(tree, held)", "links=False)")],
     "test_a_process_that_starts_during_the_last_look_puts_it_back"),
    ("a record that may be somebody's", [("ours_to_drop = os.path.lexists(held)", "ours_to_drop = True"),
                                        ("    if ours_to_drop:", "    if os.path.lexists(held):")],
     "test_moved_by_hand_after_the_decision_it_keeps_git_s_record"),
    ("a finished restore's lock", [("        settle_restores(home, uid, device)\n", "        pass\n")],
     "test_a_restore_killed_after_its_move_is_unlocked_by_the_next_run"),
    ("a refused deletion goes back", [('if now == state["seal"] and os.path.lexists(held / ".git"):', "if False:")],
     "test_when_git_refuses_the_deletion_it_goes_back"),
    ("moved back by hand", [('if link == f"gitdir: {admin}":', "if False:")],
     "test_moved_back_by_hand_after_the_decision_it_is_live_again"),
    ("tidy only what this job holds", [('if state["id"] != stem or Path(state["held"]) != folder / stem:', "if False:")],
     "test_tidy_leaves_what_it_does_not_know"),
    ("a build directory swapped", [("if inode(held) != expected or", "if")], "test_a_build_directory_swapped_at_the_last_moment_goes_back"),
    ("an undecided build directory", [('        if state["state"] == "deleting":\n            if protected', "        if True:\n            if protected")],
     "test_killed_after_the_rename_a_build_directory_goes_back"),
    ("claims on build output", [("if path.name in claimed:\n            continue", "if False:\n            continue")],
     "test_a_claimed_worktree_keeps_its_build_output"),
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
