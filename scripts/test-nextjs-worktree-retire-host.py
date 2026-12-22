#!/usr/bin/env python3
"""Offline acceptance tests for the host's account ordering and output boundary."""
import ast
import base64
import contextlib
import gzip
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import re
import subprocess
import textwrap
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "nextjs_worktree_retire_host", Path(__file__).with_name("nextjs-worktree-retire-host.py")
)
host = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = host
SPEC.loader.exec_module(host)
ROOT = Path(__file__).resolve().parents[1]
TF = (ROOT / "nextjs-worktree-prune.tf").read_text()


def tf_block(kind, name):
    """One top-level block of the .tf file, through its closing brace at column 0."""
    match = re.search(rf'^{kind} "aws_ssm_association" "{name}" {{\n(.*?)^}}\n', TF, re.S | re.M)
    assert match, name
    return match[1]


def installed(name):
    """A script as it is installed: the retire pair without its comment lines, to fit the payload."""
    data = (ROOT / "scripts" / name).read_bytes()
    return re.sub(rb"(?m)^ *# .*\n", b"", data) if "retire" in name else data


def render_installer(job):
    """Render the installer heredoc as Terraform would for one job (gzip bytes aside)."""
    jobs = dict(re.findall(r'^    (\w+) += (\{.*\})$', TF, re.M))
    fields = dict(re.findall(r'(\w+) = "([^"]*)"', jobs[job]))
    text = TF.split("key => <<-SH\n", 1)[1].split("\n    SH\n", 1)[0] + "\n"
    text = textwrap.dedent(text)

    text = re.sub(r"\$\{job\.(\w+)\}", lambda m: fields[m[1]], text)
    text = re.sub(r"\$\{local\.(\w+)\}", lambda m: re.search(rf'^  {m[1]} = "(.*)"$', TF, re.M)[1], text)
    code = r'local\.worktree_prune_code\["([^"]+)"\]'
    text = re.sub(r"\$\{base64gzip\(" + code + r"\)\}",
                  lambda m: base64.b64encode(gzip.compress(installed(m[1]))).decode(), text)
    text = re.sub(r"\$\{sha256\(" + code + r"\)\}", lambda m: hashlib.sha256(installed(m[1])).hexdigest(), text)
    assert "${" not in text and "%{" not in text, "unrendered Terraform interpolation"
    return text


class HostCleanup(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        owed = patch.object(host, "OWED", Path(folder.name) / "owed")
        owed.start()
        self.addCleanup(owed.stop)

    def test_installed_calendar_checks_on_consecutive_hours_across_midnight(self):
        installer = (Path(__file__).resolve().parents[1] / "nextjs-worktree-prune.tf").read_text()
        calendar = next(line.strip().removeprefix("OnCalendar=") for line in installer.splitlines()
                        if line.strip().startswith("OnCalendar="))
        schedule = subprocess.check_output(
            ["systemd-analyze", "calendar", "--base-time=2026-11-22 22:31:00 UTC", "--iterations=3", calendar],
            text=True, env={**os.environ, "TZ": "UTC", "LC_ALL": "C"},
        )
        for when in ("2026-11-22 23:30:00", "2026-11-23 00:30:00", "2026-11-23 01:30:00"):
            self.assertIn(when, schedule)

    def test_each_installer_is_valid_shell_and_pins_the_script_pair(self):
        for job in ("nextjs",):
            text = render_installer(job)
            subprocess.run(["sh", "-n"], input=text, text=True, check=True)
            for name in ("nextjs-worktree-retire-host.py", "nextjs-worktree-retire.py"):
                digest = hashlib.sha256(installed(name)).hexdigest()
                # Once for the install check, once in the entry wrapper's check.
                self.assertEqual(text.count(digest), 2, (job, name))
            # The installer touches only its own files and timer: no package
            # manager, and no restart of any other unit.
            self.assertIsNone(re.search(r"\b(apt|apt-get|dpkg|snap)\b", text), job)
            self.assertEqual(re.findall(r"systemctl (\S+)", text),
                             ["daemon-reload", "enable", "is-enabled", "is-active", "show"])

    def test_the_installed_copy_is_the_tested_program_and_fits(self):
        self.assertIn(r'strcontains(file, "retire") ? "/(?m)^ *# .*\n/" : "/$^/"', TF)
        for name in ("nextjs-worktree-retire-host.py", "nextjs-worktree-retire.py"):
            # Without the comment lines, in the program and in the script it carries, nothing else differs.
            trees = [ast.parse(data) for data in ((ROOT / "scripts" / name).read_bytes(), installed(name))]
            for tree in trees:
                for node in ast.walk(tree):
                    if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith("#!"):
                        node.value = ast.dump(ast.parse(node.value))
            self.assertEqual(*map(ast.dump, trees))
        # Terraform refuses 60,000. Its gzip is some hundreds larger than this one, so stay well clear.
        self.assertLess(len(render_installer("nextjs")), 58000)

    def test_the_installed_job_removes_nothing_until_a_person_says_so(self):
        self.assertIn("ExecStart=/usr/local/sbin/nextjs-worktree-prune --apply --removals-approved no\n",
                      render_installer("nextjs"))
        nextjs = tf_block("resource", "nextjs_worktree_prune")
        self.assertEqual(re.findall(r"values += (.*)", nextjs), ["[local.nextjs_live_instance.id]"])

    def run_main(self, *argv, pressure=False, busy=(), fails=(), clock=None):
        """What one run of the driver asks of the accounts' workers, in order."""
        asked = []

        def query(account, mode, *rest):
            asked.append((account, mode))
            if (account, mode) in fails:
                raise host.AccountWorkerFailed("no")
            return {"--list": self.listed(("ab"[account == "ejc3"] * 64, 1)), "--tidy": dict.fromkeys(host.TIDY_KEYS, 0),
                    "--remove": {"status": "held"}}.get(mode) or ({} if "watch" in mode else self.build_answer("done"))

        self.said = io.StringIO()
        with patch.object(sys, "argv", ["driver", *argv]), patch.object(host.os, "geteuid", return_value=0), patch.object(
            host, "pressured", return_value=pressure
        ), patch.object(host, "managed_accounts", return_value=["ubuntu", "ejc3"]), patch.object(
            host, "host_busy_accounts", side_effect=lambda names: set(names) & set(busy)
        ), patch.object(host, "query_worker", query), patch.object(
            host.time, "monotonic", side_effect=clock or time.monotonic
        ), contextlib.redirect_stdout(self.said), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) if fails else contextlib.suppress(SystemExit if clock else ()):
                host.main()
        return asked

    def test_until_removals_are_approved_it_only_looks_and_lists(self):
        for approval in ((), ("--removals-approved", "no")):
            for pressure in (False, True):
                asked = self.run_main("--apply", *approval, pressure=pressure)
                self.assertEqual(asked[:4], [("ubuntu", "--watch"), ("ejc3", "--watch"), ("ubuntu", "--list"), ("ejc3", "--list")])
                # Under pressure it says how much build output could go, and takes none.
                self.assertEqual(asked[4:], [("ubuntu", "--builds"), ("ejc3", "--builds")] if pressure else [])
                self.assertIn("until a person approves", self.said.getvalue())
        # The approval alone, without --apply, is a preview too.
        self.assertEqual(self.run_main("--removals-approved", "yes"), [("ubuntu", "--list"), ("ejc3", "--list")])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.run_main("--apply", "--removals-approved", "maybe")

    def test_once_approved_it_retires_on_a_healthy_disk_and_leaves_build_output(self):
        approved = ("--apply", "--removals-approved", "yes")
        self.assertEqual(self.run_main(*approved), [
            ("ubuntu", "--watch"), ("ejc3", "--watch"), ("ubuntu", "--tidy"), ("ejc3", "--tidy"),
            ("ubuntu", "--list"), ("ejc3", "--list"), ("ejc3", "--remove"), ("ubuntu", "--remove")])
        self.assertEqual(self.run_main(*approved, pressure=True)[-2:], [("ubuntu", "--clean-builds"), ("ejc3", "--clean-builds")])

    def test_a_home_a_host_process_uses_is_left_alone_throughout(self):
        asked = self.run_main("--apply", "--removals-approved", "yes", pressure=True, busy=("ejc3",))
        # What the host process did there is unknown, so its worktrees' quiet time starts again.
        self.assertEqual({mode for account, mode in asked if account == "ejc3"}, {"--unwatch"})
        self.assertNotIn(("ejc3", "--unwatch"), self.run_main(busy=("ejc3",)), "a preview changes nothing")

    def test_one_account_s_failure_stops_only_that_account(self):
        approved = ("--apply", "--removals-approved", "yes")
        for fails, busy in (((("ejc3", "--unwatch"),), ("ejc3",)), ((("ejc3", "--watch"),), ())):
            asked = self.run_main(*approved, pressure=True, busy=busy, fails=fails)
            self.assertEqual([mode for account, mode in asked if account == "ubuntu"],
                             ["--watch", "--tidy", "--list", "--remove", "--clean-builds"])
            self.assertEqual({mode for account, mode in asked if account == "ejc3"}, {fails[0][1]})
            (host.OWED / "ejc3").unlink(missing_ok=True)

    def test_a_watch_still_to_be_restarted_is_not_forgotten(self):
        def main(looks, fails=(), clock=None):
            asked = []

            def query(account, mode, *rest):
                asked.append(mode)
                if mode in fails:
                    raise host.AccountWorkerFailed("no")
                return {"--list": self.listed(("a" * 64, 1), ("b" * 64, 2)), "--remove": {"status": "held"},
                        "--tidy": dict.fromkeys(host.TIDY_KEYS, 0)}.get(mode, {})

            looks = iter(looks)
            with patch.object(sys, "argv", ["driver", "--apply", "--removals-approved", "yes"]), patch.object(
                host.os, "geteuid", return_value=0), patch.object(host, "pressured", return_value=False), patch.object(
                host, "managed_accounts", return_value=["ejc3"]), patch.object(
                host, "host_busy_accounts", side_effect=lambda names: set(names) if next(looks, False) else set()
            ), patch.object(host, "query_worker", query), patch.object(
                host.time, "monotonic", side_effect=clock or time.monotonic
            ), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                    contextlib.suppress(SystemExit):
                host.main()
            return asked

        whole = ["--watch", "--tidy", "--list", "--remove", "--remove"]
        self.assertEqual(main([]), whole)
        # A host process is there only at the look before the first removal, and the restart fails.
        self.assertEqual(main([False, False, False, True], ["--unwatch"]), ["--watch", "--tidy", "--list", "--unwatch"])
        # The process has gone by the next run, which owes the restart before anything else.
        self.assertEqual(main([], ["--unwatch"]), ["--unwatch"])
        self.assertEqual(main([])[0], "--unwatch")
        self.assertEqual(main([]), whole)
        # A disk too full to note it does not stop the restart.
        with patch.object(host.Path, "touch", side_effect=OSError(28, "No space left on device")):
            self.assertEqual(main([True])[0], "--unwatch")
            # If that fails too, nothing of the account goes in this run.
            self.assertEqual(main([False, False, False, True], ["--unwatch"]), ["--watch", "--tidy", "--list", "--unwatch"])
        # Seen once the run's time is up: no worker starts, and the next run owes it.
        now = iter([0])
        self.assertEqual(main([True], clock=lambda: next(now, host.RUN_SECONDS)), [])
        self.assertEqual(main([])[0], "--unwatch")

    def test_no_worker_starts_once_the_run_s_time_is_up(self):
        for calls in range(1, 8):
            now = iter([0] * calls)
            asked = self.run_main("--apply", "--removals-approved", "yes", pressure=True,
                                  clock=lambda now=now: next(now, host.RUN_SECONDS))
            self.assertLess(len(asked), calls)

    def test_a_first_run_can_be_one_account(self):
        asked = self.run_main("--apply", "--removals-approved", "yes", "--only", "ejc3", "--limit", "1")
        self.assertEqual({account for account, _ in asked}, {"ejc3"})
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.run_main("--only", "nobody")

    def test_an_account_that_could_not_be_listed_keeps_its_build_output(self):
        def clean(*_):
            raise host.IncompleteAccounts("ejc3")

        built = []
        with patch.object(sys, "argv", ["driver", "--apply", "--removals-approved", "yes"]), patch.object(
            host.os, "geteuid", return_value=0
        ), patch.object(host, "pressured", return_value=True), patch.object(
            host, "managed_accounts", return_value=["ubuntu", "ejc3"]
        ), patch.object(host, "host_busy_accounts", return_value=set()), patch.object(host, "tidy"), patch.object(
            host, "query_worker"
        ), patch.object(
            host, "clean", clean
        ), patch.object(host, "clean_builds", side_effect=lambda account, *_: built.append(account)), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            host.main()
        self.assertEqual(built, ["ubuntu"])

    def test_one_run_removes_at_most_a_few_per_account(self):
        tokens = [f"{n:064x}" for n in range(host.MAX_REMOVALS + 5)]
        removals = []

        def query(account, mode, *rest):
            if mode == "--list":
                return self.listed(*((t, n) for n, t in enumerate(tokens)))
            removals.append((account, rest[0]))
            # One that is skipped does not use up the allowance.
            return {"status": "skipped", "reason": "busy"} if rest[0] == tokens[0] else {"status": "held"}

        with contextlib.redirect_stdout(io.StringIO()):
            host.clean(["ubuntu", "ejc3"], query, lambda: True, True, lambda _: set())
        for account in ("ubuntu", "ejc3"):
            self.assertEqual([t for a, t in removals if a == account], tokens[:host.MAX_REMOVALS + 1])

    def test_worker_answers_are_bounded(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            host.tidy("ejc3", lambda *a: dict.fromkeys(host.TIDY_KEYS, 2))
            host.print_kept("ejc3", {"busy": 1, "open-pr": 3})
        self.assertIn("ejc3 keeps 4 worktrees: open-pr 3, busy 1", out.getvalue())
        for bad in ({"deleted": 1}, {**dict.fromkeys(host.TIDY_KEYS, 0), "deleted": -1},
                    {**dict.fromkeys(host.TIDY_KEYS, 0), "x": 1}, []):
            with self.assertRaises(ValueError):
                host.tidy("ejc3", lambda *a, bad=bad: bad)
        for bad in (None, {"/home/x": 1}, {"busy": -1}, {"busy": True}):
            with self.assertRaises(ValueError):
                host.print_kept("ejc3", bad)
        for bad in ({"status": "gone"}, {"status": "skipped", "reason": "/home/x"}, {"status": "held", "x": 1}, None):
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(ValueError):
                host.clean(["ejc3"], lambda account, mode, *rest, bad=bad: self.listed(("a" * 64, 1))
                           if mode == "--list" else bad, lambda: True, True, lambda _: set())

    @staticmethod
    def listed(*rows):
        return {"candidates": [{"token": token, "age_ns": age} for token, age in rows], "kept": {}}

    def test_without_host_only_a_missing_config_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(
            host, "CONFIG", Path(temp) / "absent.json"
        ), patch.object(sys, "argv", ["driver", "--apply"]), patch.object(
            host.os, "geteuid", return_value=0
        ), patch.object(host, "pressured", return_value=True), patch.object(
            host, "clean", side_effect=AssertionError("cleaned without an account list")
        ), patch.object(host.subprocess, "run", side_effect=AssertionError("machinectl called")), \
                contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as stop:
            host.main()
        self.assertEqual(stop.exception.code, 1)
        self.assertIn("stopped (FileNotFoundError)", err.getvalue())

    def test_oldest_across_accounts_and_stop_on_relief(self):
        calls = []
        listings = {
            "ubuntu": [{"token": "a" * 64, "age_ns": 100}],
            "colton": [{"token": "b" * 64, "age_ns": 80}],
            "ejc3": [{"token": "c" * 64, "age_ns": 20}],
        }
        pressure = True

        def query(account, *argv):
            nonlocal pressure
            calls.append((account, *argv))
            if argv[0] == "--list":
                return {"candidates": listings[account], "kept": {}}
            if account == "colton":
                pressure = False
            return {"status": "held"}

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(host.clean(listings, query, lambda: pressure, True, lambda _: set()), 2)
        self.assertEqual(calls, [
            ("ubuntu", "--list"), ("colton", "--list"), ("ejc3", "--list"),
            ("ejc3", "--remove", "c" * 64), ("colton", "--remove", "b" * 64),
        ])

    def test_audit_lists_without_invoking_removal(self):
        def query(account, *argv):
            self.assertEqual((account, *argv), ("ubuntu", "--list"))
            return self.listed(("a" * 64, 100))

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(host.clean(["ubuntu"], query, lambda: True, False, lambda _: set()), 0)
        self.assertIn("eligible ubuntu", out.getvalue())

    def test_bad_account_is_preserved_without_blocking_healthy_accounts(self):
        calls = []

        def query(account, *argv):
            calls.append((account, *argv))
            if account == "ejc3":
                return self.listed(("--apply", 1))
            if account == "connor":
                raise TimeoutError("untrusted details")
            if argv[0] == "--list":
                age = 50 if account == "ubuntu" else 10
                return self.listed((account[0] * 64 if account == "colton" else "a" * 64, age))
            return {"status": "held"}

        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(host.IncompleteAccounts):
            host.clean(["ubuntu", "ejc3", "connor", "colton"], query, lambda: True, True, lambda _: set())
        self.assertEqual(calls, [
            ("ubuntu", "--list"), ("ejc3", "--list"), ("connor", "--list"), ("colton", "--list"),
            ("colton", "--remove", "c" * 64), ("ubuntu", "--remove", "a" * 64),
        ])
        self.assertIn("preserving ejc3; listing failed (ValueError)", out.getvalue())
        self.assertIn("preserving connor; listing failed (TimeoutError)", out.getvalue())
        self.assertIn("2 eligible, 2 retired, 2 accounts not ranked", out.getvalue())
        self.assertNotIn("untrusted details", out.getvalue())

    def test_host_process_preserves_a_container_home_before_list_and_remove(self):
        with tempfile.TemporaryDirectory() as temp:
            proc = Path(temp)

            def process(pid, namespace, cwd, fd=None):
                path = proc / pid
                (path / "ns").mkdir(parents=True)
                (path / "ns/pid").symlink_to(namespace)
                (path / "cwd").symlink_to(cwd)
                (path / "fd").mkdir()
                if fd:
                    (path / "fd/4").symlink_to(fd)

            process("self", "pid:[10]", "/")
            process("1", "pid:[10]", "/", "/home/colton/worktree/held-file")
            process("2", "pid:[20]", "/home/connor/worktree")
            process("4", "pid:[10]", "/")
            (proc / "4/maps").write_text("7f00-7f01 r-xp 00000000 08:01 1    /home/mapped/lib.so\n")
            calls = []
            listings = {"ubuntu": ("a", 100), "ejc3": ("b", 20), "connor": ("c", 50)}

            def query(account, *args):
                calls.append((account, *args))
                if args[0] == "--list":
                    token, age = listings[account]
                    if account == "connor":
                        process("3", "pid:[10]", "/home/ejc3/worktree/subdir")
                    return self.listed((token * 64, age))
                return {"status": "held"}

            with patch.object(host, "PROC", proc), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(host.clean(
                    ["ubuntu", "colton", "ejc3", "connor", "mapped"], query, lambda: True, True,
                    host.host_busy_accounts,
                ), 2)
            self.assertEqual(calls, [
                ("ubuntu", "--list"), ("ejc3", "--list"), ("connor", "--list"),
                ("connor", "--remove", "c" * 64), ("ubuntu", "--remove", "a" * 64),
            ])

    @staticmethod
    def build_answer(status, next_=None, **counts):
        return {"status": status, "next": next_, **{k: counts.get(k, 0) for k in host.BUILD_COUNTS}}

    def test_build_pass_follows_the_cursor_and_stops_when_pressure_clears(self):
        calls = []
        pressure = [True, True, False]
        answers = [self.build_answer("more", "1:" + "a" * 64, worktrees=2, dirs=3, bytes=10),
                   self.build_answer("more", "2:" + "b" * 64, worktrees=1, dirs=1, bytes=5, failed=1)]

        def query(account, *argv):
            calls.append((account, *argv))
            return answers.pop(0)

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            totals = host.clean_builds("ubuntu", query, lambda: pressure.pop(0), True, float("inf"))
        self.assertEqual(calls, [("ubuntu", "--clean-builds"), ("ubuntu", "--clean-builds", "--after", "1:" + "a" * 64)])
        self.assertEqual(totals, {"worktrees": 3, "dirs": 4, "bytes": 15, "failed": 1})
        self.assertIn("build output healthy: 3 worktrees, 4 directories, 15 bytes", out.getvalue())

    def test_build_preview_only_counts_and_ignores_pressure(self):
        calls = []

        def query(account, *argv):
            calls.append(argv)
            return self.build_answer("done", worktrees=4, dirs=9, bytes=2 * 1024**3)

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            host.clean_builds("ubuntu", query, lambda: self.fail("preview checked pressure"), False, float("inf"))
        self.assertEqual(calls, [("--builds",)])
        self.assertIn("4 worktrees, 9 directories, 2147483648 bytes (2.0 GiB) removable", out.getvalue())

    def test_build_pass_stops_at_its_deadline(self):
        now = [0]

        def query(account, *argv):
            now[0] = host.RUN_SECONDS
            return self.build_answer("more", "1:" + "a" * 64)

        with contextlib.redirect_stdout(io.StringIO()) as out:
            host.clean_builds("ubuntu", query, lambda: True, True, host.RUN_SECONDS, clock=lambda: now[0])
        self.assertIn("build output out of time", out.getvalue())

    def test_build_pass_refuses_bad_or_stalled_answers(self):
        cursor = "1:" + "a" * 64
        for answers in ([{"status": "done"}], [self.build_answer("removed")],
                        [self.build_answer("done", worktrees=-1)], [self.build_answer("done", bytes=True)],
                        [self.build_answer("done", "/home/ubuntu/src/x")], [self.build_answer("more")],
                        [self.build_answer("more", cursor), self.build_answer("more", cursor)]):
            with self.subTest(answers=answers), contextlib.redirect_stdout(io.StringIO()), \
                    self.assertRaises(ValueError):
                host.clean_builds("ubuntu", lambda *_: answers.pop(0), lambda: True, True, float("inf"))

    def test_untrusted_stdout_is_bounded_before_json_parsing(self):
        with tempfile.TemporaryDirectory() as temp:
            script = Path(temp) / "worker.py"
            script.write_text("print('a' * (65 * 1024))\n", encoding="utf-8")
            with patch.object(host, "WORKER", script), patch.object(
                host, "worker_command", return_value=[sys.executable, "-I", "-"]
            ), self.assertRaisesRegex(ValueError, "output exceeded"):
                host.query_worker("ubuntu", "--list")

    def test_listed_account_timeout_is_not_treated_as_offline(self):
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / "config.json"
            config.write_text('{"users":{"ejc3":{}}}', encoding="utf-8")
            responses = [subprocess.CompletedProcess([], 0, b"ejc3 container systemd-nspawn\n"),
                         subprocess.TimeoutExpired("machinectl show", 10)]
            with patch.object(host, "CONFIG", config), patch.object(
                host.subprocess, "run", side_effect=responses
            ), self.assertRaises(subprocess.TimeoutExpired):
                host.managed_accounts()


if __name__ == "__main__":
    unittest.main(buffer=True)
