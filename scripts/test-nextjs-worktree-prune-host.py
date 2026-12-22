#!/usr/bin/env python3
"""Offline acceptance tests for the host's account ordering and output boundary."""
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
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "nextjs_worktree_prune_host", Path(__file__).with_name("nextjs-worktree-prune-host.py")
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


def render_installer(job):
    """Render the installer heredoc as Terraform would for one job (gzip bytes aside)."""
    jobs = dict(re.findall(r'^    (\w+) += (\{.*\})$', TF, re.M))
    fields = dict(re.findall(r'(\w+) = "([^"]*)"', jobs[job]))
    text = TF.split("key => <<-SH\n", 1)[1].split("\n    SH\n", 1)[0] + "\n"
    text = textwrap.dedent(text)

    def script(name):
        return ROOT / "scripts" / name

    text = re.sub(r'\$\{base64gzip\(file\("\$\{path\.module\}/scripts/([^"]+)"\)\)\}',
                  lambda m: base64.b64encode(gzip.compress(script(m[1]).read_bytes())).decode(), text)
    text = re.sub(r'\$\{filesha256\("\$\{path\.module\}/scripts/([^"]+)"\)\}',
                  lambda m: hashlib.sha256(script(m[1]).read_bytes()).hexdigest(), text)
    text = re.sub(r"\$\{job\.(\w+)\}", lambda m: fields[m[1]], text)
    assert "${" not in text and "%{" not in text, "unrendered Terraform interpolation"
    return text


class HostCleanup(unittest.TestCase):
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
        for job in ("nextjs", "fcvm"):
            text = render_installer(job)
            subprocess.run(["sh", "-n"], input=text, text=True, check=True)
            for name in ("nextjs-worktree-prune-host.py", "nextjs-worktree-prune.py"):
                digest = hashlib.sha256((ROOT / "scripts" / name).read_bytes()).hexdigest()
                # Once for the install check, once in the entry wrapper's check.
                self.assertEqual(text.count(digest), 2, (job, name))
            # The installer touches only its own files and timer: no package
            # manager, and no restart of any other unit.
            self.assertIsNone(re.search(r"\b(apt|apt-get|dpkg|snap)\b", text), job)
            self.assertEqual(re.findall(r"systemctl (\S+)", text),
                             ["daemon-reload", "enable", "is-enabled", "is-active", "show"])

    def test_nextjs_job_is_steady_and_fcvm_job_is_host_only(self):
        nextjs, fcvm = render_installer("nextjs"), render_installer("fcvm")
        self.assertIn("ExecStart=/usr/local/sbin/nextjs-worktree-prune --apply --steady\n", nextjs)
        self.assertIn("/run/nextjs-worktree-prune.lock", nextjs)
        # Outside the embedded base64 payloads, whose letters can spell anything.
        self.assertNotIn("fcvm", re.sub(r"[A-Za-z0-9+/=]{200,}", "", nextjs))
        self.assertIn("ExecStart=/usr/local/sbin/fcvm-worktree-prune --apply --host-only --idle-days 14\n", fcvm)
        for unit in ("/etc/systemd/system/fcvm-worktree-prune.service",
                     "/etc/systemd/system/fcvm-worktree-prune.timer", "/run/fcvm-worktree-prune.lock",
                     "Nice=15", "IOSchedulingClass=idle", "NoNewPrivileges=yes", "TimeoutStartSec=45min",
                     "systemctl enable --now fcvm-worktree-prune.timer"):
            self.assertIn(unit, fcvm)
        self.assertNotIn("/etc/systemd/system/nextjs-worktree-prune", fcvm)
        # The driver loads its worker from this one path on both hosts.
        self.assertIn("/usr/local/lib/nextjs-worktree-prune/driver.py", fcvm)
        self.assertIn("/usr/local/lib/nextjs-worktree-prune/worker.py", fcvm)
        self.assertEqual(host.WORKER.name, "worker.py")

    def test_fcvm_association_targets_only_fcvm_arm(self):
        block = tf_block("resource", "fcvm_arm_worktree_prune")
        self.assertIn("count = var.enable_firecracker_instance ? 1 : 0", block)
        self.assertEqual(re.findall(r"values += (.*)", block), ["[aws_instance.firecracker_dev[0].id]"])
        self.assertIn('commands         = local.worktree_prune_install["fcvm"]', block)
        nextjs = tf_block("resource", "nextjs_worktree_prune")
        self.assertEqual(re.findall(r"values += (.*)", nextjs), ["[local.nextjs_live_instance.id]"])
        self.assertIn('commands         = local.worktree_prune_install["nextjs"]', nextjs)

    def test_host_only_cleans_ubuntu_without_machinectl(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(
            host, "CONFIG", Path(temp) / "absent.json"
        ), patch.object(host.subprocess, "run", side_effect=AssertionError("machinectl called")), patch.object(
            host.subprocess, "Popen", side_effect=AssertionError("command run")
        ):
            self.assertEqual(host.managed_accounts(host_only=True), ["ubuntu"])
            # Only ubuntu is cleaned, so no host process scan is needed either.
            with patch.object(host, "PROC", Path(temp) / "no-proc"):
                self.assertEqual(host.host_busy_accounts(["ubuntu"]), set())
            for argv, applies in ((["driver", "--apply", "--host-only"], True), (["driver", "--host-only"], False)):
                seen = self.run_main(argv, accounts=None)
                self.assertEqual(seen, [*([("tidy", "ubuntu")] if applies else []),
                                        ("clean", ["ubuntu"], applies, 7), ("builds", "ubuntu", applies)])

    def run_main(self, argv, accounts=("ubuntu", "ejc3"), pressure=True, busy=()):
        """What one run of the driver would do, in order."""
        seen = self.seen = []
        self.unwatched = []
        real = host.managed_accounts
        with patch.object(sys, "argv", argv), patch.object(host.os, "geteuid", return_value=0), patch.object(
            host, "pressured", return_value=pressure
        ), patch.object(
            host, "managed_accounts", side_effect=(lambda only: list(accounts)) if accounts else real
        ), patch.object(host, "host_busy_accounts", side_effect=lambda names: set(names) & set(busy)), patch.object(
            host, "query_worker", side_effect=lambda account, mode: self.unwatched.append((account, mode))
        ), patch.object(
            host, "tidy", side_effect=lambda account, query: seen.append(("tidy", account))
        ), patch.object(
            host, "clean", side_effect=lambda names, query, proceed, apply, busy_, days, limit: seen.append(
                ("clean", names, apply, days))
        ), patch.object(
            host, "clean_builds", side_effect=lambda account, query, pressure_, apply, deadline: seen.append(
                ("builds", account, apply))
        ), contextlib.redirect_stdout(io.StringIO()):
            host.main()
        return seen

    def test_steady_retires_on_a_healthy_disk_but_leaves_build_output(self):
        # Even without --steady, what an earlier run left is seen to.
        self.assertEqual(self.run_main(["driver", "--apply"], pressure=False), [("tidy", "ubuntu"), ("tidy", "ejc3")])
        self.assertEqual(self.run_main(["driver"], pressure=False), [])
        self.assertEqual(self.run_main(["driver", "--apply", "--steady"], pressure=False),
                         [("tidy", "ubuntu"), ("tidy", "ejc3"), ("clean", ["ubuntu", "ejc3"], True, 7)])
        self.assertEqual(self.run_main(["driver", "--apply", "--steady"])[-2:],
                         [("builds", "ubuntu", True), ("builds", "ejc3", True)])

    def test_a_home_a_host_process_uses_is_left_alone_throughout(self):
        seen = self.run_main(["driver", "--apply", "--steady"], busy=("ejc3",))
        self.assertNotIn("ejc3", [row[1] for row in seen if row[0] != "clean"])
        # What the host process did there is unknown, so its worktrees' quiet time starts again.
        self.assertIn(("ejc3", "--unwatch"), self.unwatched)
        self.assertEqual({row for row in self.unwatched if row[0] != "ejc3"}, {("ubuntu", "--watch")})
        self.assertNotIn(("ejc3", "--watch"), self.unwatched)
        self.run_main(["driver", "--steady"], busy=("ejc3",))
        self.assertEqual(self.unwatched, [], "a preview changes nothing")

    def test_a_first_run_can_be_one_account(self):
        self.assertEqual(self.run_main(["driver", "--apply", "--steady", "--only", "ejc3", "--limit", "1"], pressure=False),
                         [("tidy", "ejc3"), ("clean", ["ejc3"], True, 7)])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.run_main(["driver", "--only", "nobody"])

    def test_an_account_that_could_not_be_listed_keeps_its_build_output(self):
        def clean(*_):
            raise host.IncompleteAccounts("ejc3")

        built = []
        with patch.object(sys, "argv", ["driver", "--apply", "--steady"]), patch.object(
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

    def test_less_than_a_week_is_refused(self):
        for days in ("0", "6", "-1", "x"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.run_main(["driver", "--apply", "--idle-days", days])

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
            host.clean(["ubuntu", "ejc3"], query, lambda: True, True, lambda _: set(), 7)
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
                           if mode == "--list" else bad, lambda: True, True, lambda _: set(), 7)

    @staticmethod
    def listed(*rows):
        return {"candidates": [{"token": token, "age_ns": age} for token, age in rows], "kept": {}}

    def test_host_only_refuses_a_container_host(self):
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / "config.json"
            config.write_text('{"users":{"ejc3":{}}}', encoding="utf-8")
            with patch.object(host, "CONFIG", config), patch.object(
                host.subprocess, "run", side_effect=AssertionError("machinectl called")
            ), self.assertRaisesRegex(ValueError, "host-only"):
                host.managed_accounts(host_only=True)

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

    def test_host_only_refuses_a_dangling_config_symlink(self):
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / "config.json"
            config.symlink_to(Path(temp) / "missing.json")
            with patch.object(host, "CONFIG", config), self.assertRaisesRegex(ValueError, "host-only"):
                host.managed_accounts(host_only=True)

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
            calls.append((account, *argv[:-2]))
            if argv[0] == "--list":
                return {"candidates": listings[account], "kept": {}}
            if account == "colton":
                pressure = False
            return {"status": "held"}

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(host.clean(listings, query, lambda: pressure, True, lambda _: set(), 7), 2)
        self.assertEqual(calls, [
            ("ubuntu", "--list"), ("colton", "--list"), ("ejc3", "--list"),
            ("ejc3", "--remove", "c" * 64), ("colton", "--remove", "b" * 64),
        ])

    def test_audit_lists_without_invoking_removal(self):
        def query(account, *argv):
            self.assertEqual((account, *argv), ("ubuntu", "--list", "--idle-days", "7"))
            return self.listed(("a" * 64, 100))

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(host.clean(["ubuntu"], query, lambda: True, False, lambda _: set(), 7), 0)
        self.assertIn("eligible ubuntu", out.getvalue())

    def test_bad_account_is_preserved_without_blocking_healthy_accounts(self):
        calls = []

        def query(account, *argv):
            calls.append((account, *argv[:-2]))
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
            host.clean(["ubuntu", "ejc3", "connor", "colton"], query, lambda: True, True, lambda _: set(), 7)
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
                calls.append((account, *args[:-2]))
                if args[0] == "--list":
                    token, age = listings[account]
                    if account == "connor":
                        process("3", "pid:[10]", "/home/ejc3/worktree/subdir")
                    return self.listed((token * 64, age))
                return {"status": "held"}

            with patch.object(host, "PROC", proc), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(host.clean(
                    ["ubuntu", "colton", "ejc3", "connor", "mapped"], query, lambda: True, True,
                    host.host_busy_accounts, 7,
                ), 2)
            self.assertEqual(calls, [
                ("ubuntu", "--list"), ("ejc3", "--list"), ("connor", "--list"),
                ("connor", "--remove", "c" * 64), ("ubuntu", "--remove", "a" * 64),
            ])

    def test_host_only_on_a_nextjs_host_stops_before_the_build_pass(self):
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / "config.json"
            config.write_text('{"users":{"ejc3":{}}}', encoding="utf-8")
            with patch.object(sys, "argv", ["driver", "--apply", "--host-only"]), patch.object(
                host.os, "geteuid", return_value=0
            ), patch.object(host, "CONFIG", config), patch.object(host, "pressured", return_value=True), \
                    patch.object(host, "clean_builds", side_effect=AssertionError("ran on a refused host")), \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stop:
                host.main()
            self.assertEqual(stop.exception.code, 1)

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
