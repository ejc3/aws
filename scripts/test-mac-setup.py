#!/usr/bin/env python3
"""The MacBook's agent tools (scripts/mac/bin), exercised on any POSIX box with perl and sh."""

from pathlib import Path
import contextlib
import hashlib
import os
import plistlib
import re
import shlex
import shutil
import signal
import subprocess
import tarfile
import tempfile
import time
import unittest
import uuid
import zipfile

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "scripts" / "mac" / "bin"


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="mac-setup-test-"))
        self.addCleanup(shutil.rmtree, self.temp, True)
        self.state = self.temp / "state"
        self.env = dict(os.environ, MAC_STATE_DIR=str(self.state), HOME=str(self.temp))
        self.env.pop("MAC_BUILD_SLOT", None)
        self.env.pop("MAC_LEASE", None)
        self.env["MAC_BUILD_CALLERS_END"] = str(os.getpid())  # each process a test starts is a script of its own

    def run_(self, *args, env=None, timeout=20):
        return subprocess.run([str(a) for a in args], capture_output=True, text=True, timeout=timeout,
                              env=env or self.env)


class Shim(Base):
    """Which invocations take a build slot, and that everything else runs the real tool untouched."""

    def setUp(self):
        super().setUp()
        self.real = self.temp / "real"
        self.real.mkdir()
        for tool in ("swift", "xcodebuild", "xcrun"):
            p = self.real / tool
            p.write_text(f'#!/bin/sh\necho "real {tool} slot=${{MAC_BUILD_SLOT:-none}} $*"\n')
            p.chmod(0o755)
        self.shims = self.temp / "bin"
        self.shims.mkdir()
        for tool in ("swift", "xcodebuild", "xcrun"):
            (self.shims / tool).symlink_to(BIN / "mac-build-shim")
        self.env.update(MAC_REAL_BIN_DIR=str(self.real), MAC_BUILD=str(BIN / "mac-build"))

    def out(self, tool, *args):
        r = self.run_(self.shims / tool, *args)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def assert_capped(self, tool, *args):
        self.assertRegex(self.out(tool, *args), r"slot=[12]\b", f"{tool} {args} should take a slot")

    def assert_passed(self, tool, *args):
        self.assertIn("slot=none", self.out(tool, *args), f"{tool} {args} should run directly")

    def test_swift_builds_take_a_slot_other_subcommands_do_not(self):
        for sub in ("build", "test", "run"):
            self.assert_capped("swift", sub, "-c", "release")
        for args in (("--version",), ("package", "resolve"), ()):
            self.assert_passed("swift", *args)

    def test_xcodebuild_builds_unless_it_is_asked_for_information(self):
        self.assert_capped("xcodebuild", "-scheme", "App", "archive")
        self.assert_capped("xcodebuild")
        for flag in ("-version", "-list", "-showsdks", "-showBuildSettings", "-resolvePackageDependencies"):
            self.assert_passed("xcodebuild", "-scheme", "App", flag)

    def test_xcrun_forms_are_seen_through_its_own_options(self):
        self.assert_capped("xcrun", "swift", "build", "--build-tests")
        self.assert_capped("xcrun", "--sdk", "macosx", "swift", "test")
        self.assert_capped("xcrun", "xcodebuild", "-scheme", "App", "build")
        self.assertIn("real xcrun slot=1 --sdk macosx xcodebuild archive", self.out("xcrun", "--sdk", "macosx", "xcodebuild", "archive"),
                      "xcrun's own options are kept")
        for args in (("clang", "-v"), ("--find", "swift"), ("-f", "xcodebuild"), ("xcodebuild", "-version"),
                     ("swift", "package", "resolve"), ("--show-sdk-path",)):
            self.assert_passed("xcrun", *args)

    def test_a_nested_build_runs_in_its_parents_slot(self):
        env = dict(self.env, MAC_BUILD_SLOT="2")
        r = self.run_(self.shims / "swift", "build", env=env)
        self.assertIn("slot=2 build", r.stdout)

    def test_arguments_survive_verbatim(self):
        self.assertIn("real swift slot=1 build -Xswiftc -DX=a b", self.out("swift", "build", "-Xswiftc", "-DX=a b"))


class Build(Base):
    def test_at_most_two_at_once_and_the_third_waits(self):
        sleeper = self.temp / "sleeper"
        sleeper.write_text("#!/bin/sh\necho start $1 $(date +%s.%N); sleep 2; echo end $1\n")
        sleeper.chmod(0o755)
        procs = [subprocess.Popen([str(BIN / "mac-build"), str(sleeper), str(i)], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, env=self.env) for i in range(3)]
        time.sleep(0.8)
        status = self.run_(BIN / "mac-build", "--status").stdout
        self.assertEqual(len(re.findall(r"^slot \d, held for under a minute: pid \d+", status, re.M)), 2, status)
        results = [p.communicate(timeout=30) for p in procs]
        starts = sorted(float(o.split()[2]) for o, _ in results)
        self.assertLess(starts[1] - starts[0], 1.0)
        self.assertGreaterEqual(starts[2] - starts[0], 1.5, "the third waited for a slot")
        self.assertEqual(sum("waiting for one of 2 build slots" in e for _, e in results), 1)
        self.assertIn("slot 1: free", self.run_(BIN / "mac-build", "--status").stdout)

    def test_the_command_holds_the_slot_not_the_wrapper(self):
        # exec keeps the descriptor: while the build runs, the slot reads as taken by it.
        p = subprocess.Popen([str(BIN / "mac-build"), "sh", "-c", "echo started; read end"], env=self.env, text=True,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(p.stdout.close)
        self.assertEqual(p.stdout.readline(), "started\n")
        self.assertRegex(self.run_(BIN / "mac-build", "--status").stdout, r"slot 1, held for .*?: pid %d " % p.pid)
        p.stdin.close()
        p.wait(timeout=120)

    def test_exit_status_is_the_commands(self):
        self.assertEqual(self.run_(BIN / "mac-build", "sh", "-c", "exit 7").returncode, 7)


class Slots(Base):
    """Jobs that wait on files, so a test decides when each one starts and ends."""

    def setUp(self):
        super().setUp()
        self.bin = self.temp / ".local/bin"
        self.bin.mkdir(parents=True)
        for tool in ("swift", "xcodebuild", "xcrun"):
            (self.bin / tool).symlink_to(BIN / "mac-build-shim")
        (self.bin / "mac-build").symlink_to(BIN / "mac-build")
        self.env.update(PATH=f"{self.bin}:{self.env['PATH']}", MAC_REAL_BIN_DIR=str(self.temp / "real"))
        self.jobs = []
        self.addCleanup(self.end_all)

    def end_all(self):
        for p in self.jobs:
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGKILL)
                p.wait()
        for pid in re.findall(r"^slot \d+, held for .*?: pid (\d+)", self.status(), re.M):
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(pid), signal.SIGKILL)

    def job(self, script, **env):
        with open(self.temp / f"err{len(self.jobs)}", "w") as err:
            p = subprocess.Popen(["sh", "-c", script], env=dict(self.env, T=str(self.temp), **env), start_new_session=True,
                                 stdout=subprocess.PIPE, stderr=err, text=True)
        self.addCleanup(p.stdout.close)
        self.jobs.append(p)
        return p

    def err(self, job):
        return (self.temp / f"err{self.jobs.index(job)}").read_text()

    def status(self):
        return self.run_(BIN / "mac-build", "--status", timeout=60).stdout

    def until(self, what, look):
        end = time.monotonic() + 120  # a guard against a hang, not a budget
        while not (got := look()):
            if time.monotonic() > end:  # only then: --status can ask the VM
                self.fail(f"waited 120 s for {what}\n{self.status()}")
            time.sleep(0.05)
        return got

    def there(self, name):
        self.until(f"{name} to appear", (self.temp / name).exists)

    def touch(self, name):
        (self.temp / name).touch()

    # A build that says it has started, and ends when told.
    BUILD = "mac-build sh -c 'touch $T/{0}.on; until [ -e $T/{0}.end ]; do sleep 0.05; done; touch $T/{0}.done'"


class Line(Slots):
    """First come, first served: a place in line per waiting build, gone when the build is."""

    def setUp(self):
        super().setUp()
        self.env["MAC_BUILD_SLOTS"] = "1"

    def end_all(self):
        for p in self.jobs:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(p.pid, signal.SIGCONT)
        super().end_all()

    def line(self):
        """Who waits, in order, by the name of its build."""
        return re.findall(r"^waiting, \d+: pid \d+ since .*?touch \$T/(\w+)\.on", self.status(), re.M)

    def in_line(self, names):
        jobs = {}
        for n in names:
            before = self.line()
            jobs[n] = self.job("exec " + self.BUILD.format(n))
            self.until(f"{n} to be in line", lambda: self.line() == [*before, n])
        return jobs

    def runs(self, name, but_not):
        self.there(f"{name}.on")
        self.assertEqual([n for n in but_not if (self.temp / f"{n}.on").exists()], [])

    def test_builds_start_in_the_order_they_came_and_a_dead_one_blocks_nobody(self):
        self.job(self.BUILD.format("a"))
        self.there("a.on")
        jobs = self.in_line("bcdef")
        self.until("f to be told", lambda: "after 4 that came before" in self.err(jobs["f"]))
        for dead in "bd":  # the first in line, and one in the middle
            os.killpg(jobs[dead].pid, signal.SIGKILL)
            jobs[dead].wait()
        self.assertEqual(self.line(), ["c", "e", "f"])
        self.touch("a.end")
        self.runs("c", "ef")
        # A build that comes now goes to the back, though it asks at once and the others every three seconds.
        jobs.update(self.in_line("g"))
        for now, then, rest in (("c", "e", "fg"), ("e", "f", "g"), ("f", "g", "")):
            self.touch(f"{now}.end")
            self.runs(then, rest)
        self.assertEqual(self.line(), [])

    def test_a_stopped_build_is_passed_over_and_keeps_its_place(self):
        self.job(self.BUILD.format("a"))
        self.there("a.on")
        jobs = self.in_line("bc")
        os.killpg(jobs["b"].pid, signal.SIGSTOP)
        place = min((self.state / "mac-build").glob("line.[0-9]*"), key=lambda f: int(f.suffix[1:]))
        os.utime(place, (time.time() - 121,) * 2)
        self.touch("a.end")
        self.there("c.on")
        os.killpg(jobs["b"].pid, signal.SIGCONT)
        self.until("b to be in line again", lambda: self.line() == ["b"])
        self.in_line("d")
        self.touch("c.end")
        self.runs("b", "d")

    def test_a_build_leaves_the_line_when_it_starts(self):
        self.job(self.BUILD.format("a"))
        self.there("a.on")
        self.in_line("b")
        self.touch("a.end")
        self.there("b.on")
        self.assertEqual(sorted(f.name for f in (self.state / "mac-build").glob("line*")), ["line"])


class CiVm(Slots):
    """One host build beside a CI job in this Mac's VM, two beside none, and one when the VM does not say."""

    LISTENERS = "/Users/admin/runners/mini-3/bin/Runner.Listener run\n/Users/admin/runners/mini-4/bin/Runner.Listener run\n"
    WORKER = "/Users/admin/runners/mini-3/bin.2.338.2/Runner.Worker spawnclient 159 162\n"

    def setUp(self):
        super().setUp()
        conf = self.temp / ".config/mac-setup"
        conf.mkdir(parents=True)
        (conf / "ci-vm").write_text("ci\n")
        self.env["MAC_BUILD_CI_AGAIN"] = "1"
        self.ci(self.LISTENERS)
        tart = self.bin / "tart"
        tart.write_text(f'#!/bin/sh\n[ "$*" = "exec ci /bin/ps -axo command=" ] || exit 9\n. {self.temp}/ci\n')
        tart.chmod(0o755)

    def ci(self, lists, then="exit 0"):
        new = self.temp / "ci.new"
        new.write_text(f"cat <<'E'\n{lists}E\n{then}\n")
        new.rename(self.temp / "ci")

    def second(self):
        """Starts a, then b, and says why b waits, or None when it runs."""
        self.job(self.BUILD.format("a"))
        self.there("a.on")
        b = self.job(self.BUILD.format("b"))
        self.until("b to run or wait", lambda: (self.temp / "b.on").exists() or "waiting for" in self.err(b))
        return None if (self.temp / "b.on").exists() else self.err(b)

    def test_two_builds_while_no_ci_job_runs(self):
        self.assertIsNone(self.second())
        c = self.job(self.BUILD.format("c"))
        self.until("c to wait", lambda: "waiting for one of 2 build slots" in self.err(c))

    def test_one_build_while_a_ci_job_runs_and_the_next_when_it_ends(self):
        self.ci(self.LISTENERS + self.WORKER)
        self.assertIn("a CI job is running in the ci VM: one build at a time", self.second())
        self.assertIn("now: a CI job is running", self.status())
        self.ci(self.LISTENERS)
        self.there("b.on")
        self.assertFalse((self.temp / "a.done").exists(), "a still runs: b started because the CI job ended")

    def test_the_next_build_runs_when_the_one_before_it_ends(self):
        self.ci(self.LISTENERS + self.WORKER)
        self.assertIsNotNone(self.second())
        self.touch("a.end")
        self.there("b.on")

    def test_a_ci_job_never_ends_or_stops_builds_that_run_already(self):
        self.assertIsNone(self.second())
        self.ci(self.LISTENERS + self.WORKER)
        c = self.job(self.BUILD.format("c"))
        self.until("c to wait", lambda: "waiting for" in self.err(c))
        self.touch("a.end")  # slot 1 is free, b holds slot 2: c still waits
        self.there("a.done")
        self.until("slot 1 to be free", lambda: "slot 1: free" in self.status())
        d = self.job(self.BUILD.format("d"))
        self.until("d to wait behind c", lambda: "after 1 that came before" in self.err(d))
        self.assertFalse((self.temp / "c.on").exists() or (self.temp / "d.on").exists())
        self.assertEqual([p.poll() for p in self.jobs[1:]], [None] * 3)
        self.touch("b.end")
        self.there("b.done")

    def test_whoever_waits_is_told_who_holds_the_slot_and_for_how_long(self):
        self.ci(self.LISTENERS + self.WORKER)
        a = self.job(self.BUILD.format("a"))
        self.there("a.on")
        slot = self.state / "mac-build/slot.1"
        os.utime(slot, (time.time() - 25 * 60,) * 2)
        said = lambda p: re.findall(r"^mac-build:   slot 1, held for (.*?): pid (\d+) since (.+?): sh -c", self.err(p), re.M)
        holder = re.search(r"pid (\d+) since (.+?): sh", slot.read_text()).groups()
        b = self.job(self.BUILD.format("b"))
        self.until("b to be told", lambda: said(b))
        self.assertEqual(said(b), [("25 min", *holder)])
        self.assertIn("there is nothing to do", self.err(b))
        c = self.job(self.BUILD.format("c"))
        self.until("c to be told", lambda: said(c))
        self.touch("a.end")  # b or c takes the slot, and the other hears of it, once
        self.until("the next build", lambda: (self.temp / "b.on").exists() or (self.temp / "c.on").exists())
        last = c if (self.temp / "b.on").exists() else b
        self.until("the other to be told", lambda: len(said(last)) == 2)
        self.assertNotEqual(said(last)[0][1], said(last)[1][1])
        self.assertEqual(self.err(last).count("waiting for"), 1)

    def test_no_clear_answer_means_one_build(self):
        for name, lists, then in (("the VM refuses", "", "exit 1"),
                                  ("a list without the runners", "/sbin/launchd\n", "exit 0"),
                                  ("half a list", self.LISTENERS, "exit 1"),
                                  ("no answer", self.LISTENERS, "exec sleep 600")):
            with self.subTest(name):
                self.env["MAC_BUILD_CI_TIMEOUT"] = "1"
                self.ci(lists, then)
                self.assertIn("cannot tell whether a CI job is running", self.second())
                self.end_all()
                for f in self.temp.glob("[ab].*"):
                    f.unlink()

    def test_only_the_first_in_line_asks_the_vm(self):
        """Every `tart exec` costs the VM's process an open file for good."""
        asked = self.temp / "asked"
        self.ci(self.LISTENERS + self.WORKER, f"echo $PPID >> {asked}; exit 0")
        self.assertIsNotNone(self.second())
        first = re.search(r"^waiting, 1: pid (\d+)", self.status(), re.M)[1]  # --status asks too, as itself
        behind = [self.job("exec " + self.BUILD.format(n)) for n in "cd"]
        for p in behind:
            self.until("a build to wait behind another", lambda: "that came before" in self.err(p))
        seen = asked.read_text().split().count(first)
        self.until("the first to ask again twice", lambda: asked.read_text().split().count(first) > seen + 1)
        self.assertEqual({str(p.pid) for p in behind} & set(asked.read_text().split()), set())

    def test_a_new_first_in_line_and_status_use_the_last_answer(self):
        self.env["MAC_BUILD_CI_AGAIN"] = "600"
        asked = self.temp / "asked"
        self.ci(self.LISTENERS + self.WORKER, f"echo x >> {asked}; exit 0")
        self.assertIsNotNone(self.second())
        os.killpg(self.jobs[1].pid, signal.SIGKILL)  # the one that asked
        c = self.job(self.BUILD.format("c"))
        self.until("c to wait", lambda: "a CI job is running in the ci VM" in self.err(c))
        self.assertIn("now: a CI job is running", self.status())
        self.assertEqual(asked.read_text().count("x"), 1)
        os.utime(self.state / "mac-build/ci-said", (time.time() - 601,) * 2)  # past its time
        self.until("the VM to be asked again", lambda: asked.read_text().count("x") == 2)

    def test_an_answer_that_cannot_be_shared_is_kept_by_the_build_that_asked(self):
        """A full disk: the VM is not asked again at once, over and over."""
        self.env["MAC_BUILD_CI_AGAIN"] = "600"
        asked = self.temp / "asked"
        self.ci(self.LISTENERS + self.WORKER, f"echo x >> {asked}; exit 0")
        (self.state / "mac-build/ci-said/in-the-way").mkdir(parents=True)
        self.assertIn("a CI job is running", self.second())
        self.job(self.BUILD.format("c"))
        self.until("c to be in line", lambda: len(list((self.state / "mac-build").glob("line.[0-9]*"))) == 2)
        self.assertEqual(asked.read_text().count("x"), 1)

    def test_a_build_stopped_while_it_asks_the_vm_holds_nobody_up(self):
        self.env["MAC_BUILD_SLOTS"] = "2"
        self.ci(self.LISTENERS + self.WORKER, f"touch {self.temp}/asking; until [ -e {self.temp}/answer ]; do sleep 0.05; done")
        self.job(self.BUILD.format("a"))
        self.there("a.on")
        b = self.job("exec " + self.BUILD.format("b"))
        self.there("asking")
        os.kill(b.pid, signal.SIGSTOP)
        self.addCleanup(lambda: b.poll() is None and os.kill(b.pid, signal.SIGCONT))
        place, = (self.state / "mac-build").glob("line.[0-9]*")
        os.utime(place, (time.time() - 121,) * 2)
        self.touch("a.end")
        self.there("a.done")
        self.job(self.BUILD.format("c"))
        self.there("c.on")
        self.touch("answer")

    def test_no_tart_means_one_build(self):
        (self.bin / "tart").unlink()
        self.assertIn("cannot tell", self.second())

    def test_builds_that_start_together_beside_a_ci_job_take_turns(self):
        self.ci(self.LISTENERS + self.WORKER)
        turn = "mac-build sh -c 'mkdir $T/turn || touch $T/overlap; sleep 0.2; rmdir $T/turn'"
        jobs = [self.job(turn) for _ in range(5)]
        for p in jobs:
            self.assertEqual(p.wait(120), 0)
        self.assertFalse((self.temp / "overlap").exists())


class Simulators(Slots):
    """`simctl boot` takes a slot that lasts as long as the simulator; its own script's builds use that slot."""

    def setUp(self):
        super().setUp()
        self.A, self.B = (str(uuid.uuid4()).upper() for _ in "ab")
        self.env["MAC_BUILD_SLOTS"] = "1"
        real = self.temp / "real"
        real.mkdir()
        # A booted simulator is a process named launchd_sim with the simulator's UDID in its arguments.
        sim = real / "launchd_sim"
        sim.symlink_to(shutil.which("perl"))
        (real / "sim.pl").write_text("use POSIX (); setpgrp; open STDOUT, '>/dev/null'; open STDERR, '>/dev/null'; "
                                    # CoreSimulator starts a real one, so it inherits nothing of the script's.
                                    "POSIX::close($_) for 3 .. 63; sleep 1 until -e $ARGV[1] || !-e $0")
        (real / "xcrun").write_text(f"""#!/bin/sh
echo "xcrun slot=${{MAC_BUILD_SLOT:-none}} $*" >> $T/calls
case "$2" in
  boot) rm -f $T/off.$3; id=$3; [ "$id" = "iPhone 17 (example)" ] && id={self.A}
        {sim} {real}/sim.pl /Devices/$id/data $T/off.$id & ;;
  shutdown) touch $T/off.$3 ;;
  list) printf '== Devices ==\\n    iPhone 17 (example) ({self.A}) (Shutdown) \\n    iPad ({self.B}) (Shutdown) \\n' ;;
esac
""")
        (real / "xcodebuild").write_text('#!/bin/sh\necho "xcodebuild slot=${MAC_BUILD_SLOT:-none} $*" >> $T/calls\n')
        ps = self.bin / "ps"
        ps.write_text(f'#!/bin/sh\necho $PPID >> $T/looks\nexec {shutil.which("ps")} "$@"\n')
        for f in (real / "xcrun", real / "xcodebuild", ps):
            f.chmod(0o755)

    def end_all(self):
        for u in (self.A, self.B):
            self.touch(f"off.{u}")
        super().end_all()

    def calls(self):
        return (self.temp / "calls").read_text()

    def looked(self):
        """The holder has looked at the processes more often from now than it takes to let go."""
        holder = re.search(r"^slot 1, held for .*?: pid (\d+)", self.status(), re.M)[1]
        looks = lambda: (self.temp / "looks").read_text().split().count(holder)
        enough = looks() + 5
        self.until("the holder's next looks", lambda: looks() >= enough)

    def free(self):
        self.until("the slot to be free", lambda: "slot 1: free" in self.status())

    WAIT = "until [ -e $T/{0} ]; do sleep 0.05; done; "

    def test_a_simulator_holds_a_slot_until_it_is_shut_down(self):
        self.job(f"xcrun simctl boot {self.A}; touch $T/up; {self.WAIT.format('go')} xcrun simctl shutdown {self.A}; {self.WAIT.format('end')}")
        self.there("up")
        self.assertIn(f"simulator {self.A}, booted by pid {self.jobs[0].pid}", self.status())
        other = self.job(self.BUILD.format("b"))
        self.until("the other build to wait", lambda: "waiting for" in self.err(other))
        self.assertFalse((self.temp / "b.on").exists())
        self.touch("go")
        self.there("b.on")
        self.assertIsNone(self.jobs[0].poll(), "the script still runs: the slot came free with the simulator")

    def test_the_scripts_own_builds_use_the_simulators_slot(self):
        # With one slot, a build that waited for another would never start.
        p = self.job(f"xcrun simctl boot {self.A} && xcodebuild test && (xcrun xcodebuild test) && xcrun simctl boot {self.B} && xcodebuild again")
        self.assertEqual(p.wait(120), 0, self.err(p))
        self.assertIn("xcodebuild slot=1 test", self.calls())
        self.assertIn("xcrun slot=1 xcodebuild test", self.calls())
        self.assertIn("xcodebuild slot=1 again", self.calls())
        self.assertNotIn("waiting", self.err(p))

    def test_beside_a_ci_vm_a_late_build_joins_and_the_slot_is_given_back(self):
        """The holder has looked a few times before the script builds, as on the mini (#1493)."""
        conf = self.temp / ".config/mac-setup"
        conf.mkdir(parents=True)
        (conf / "ci-vm").write_text("ci\n")
        tart = self.bin / "tart"
        tart.write_text("#!/bin/sh\necho /x/bin/Runner.Listener run; echo /x/bin/Runner.Worker spawnclient 1 2\n")
        tart.chmod(0o755)
        self.env["MAC_BUILD_SLOTS"] = "2"
        p = self.job(f"xcrun simctl boot {self.A}; touch $T/up; {self.WAIT.format('go')} xcodebuild test; touch $T/built; "
                     f"xcrun simctl shutdown {self.A}; {self.WAIT.format('end')}")
        self.there("up")
        self.looked()
        self.touch("go")
        self.there("built")
        self.assertIn("xcodebuild slot=1 test", self.calls())
        self.free()
        self.assertIsNone(p.poll(), "the script still runs: the slot came free with the simulator")

    def test_two_builds_of_one_script_take_turns_in_that_slot(self):
        turn = "mac-build sh -c 'mkdir $T/turn || touch $T/overlap; sleep 0.3; rmdir $T/turn'"
        p = self.job(f"xcrun simctl boot {self.A}; {turn} & {turn} & {turn}; wait")
        self.assertEqual(p.wait(120), 0, self.err(p))
        self.assertFalse((self.temp / "overlap").exists())

    def test_the_slot_stays_while_a_second_simulator_is_up(self):
        self.job(f"xcrun simctl boot {self.A}; xcrun simctl boot {self.B}; xcrun simctl shutdown {self.A}; touch $T/one; "
                 + self.WAIT.format("go") + f"xcrun simctl shutdown {self.B}; " + self.WAIT.format("end"))
        self.there("one")
        other = self.job(self.BUILD.format("b"))
        self.until("the other build to wait", lambda: "waiting for" in self.err(other))
        self.looked()
        self.assertFalse((self.temp / "b.on").exists())
        self.touch("go")
        self.there("b.on")

    def test_a_script_that_ends_with_its_simulator_up_gives_the_slot_back(self):
        # The second is all its shell runs, so on macOS the shell becomes it and there is no script to follow.
        for script in (f"xcrun simctl boot {self.A}; true", f"xcrun simctl boot {self.B}"):
            with self.subTest(script):
                p = self.job(script)
                p.communicate(timeout=60)  # the holder keeps no pipe of the script's open
                self.assertEqual(p.returncode, 0)
                self.free()

    def test_a_forgotten_simulator_gives_the_slot_back(self):
        self.job(f"xcrun simctl boot {self.A}; {self.WAIT.format('end')}", MAC_BUILD_SIM_IDLE="4")
        self.there("calls")
        self.free()
        self.assertIsNone(self.jobs[0].poll())

    def test_a_boot_that_fails_gives_the_slot_back_and_its_status(self):
        (self.temp / "real/xcrun").write_text("#!/bin/sh\nexit 149\n")
        self.job(f"xcrun simctl boot {self.A}; echo $? > $T/rc; {self.WAIT.format('end')}")
        self.there("rc")
        self.until("the exit status", lambda: (self.temp / "rc").read_text() == "149\n")
        self.free()

    def test_a_boot_waits_for_a_slot_like_a_build(self):
        self.job(self.BUILD.format("a"))
        self.there("a.on")
        p = self.job(f"xcrun simctl boot {self.A}; {self.WAIT.format('end')}")
        self.until("the boot to wait", lambda: "waiting for" in self.err(p))
        self.assertFalse((self.temp / "calls").exists(), "not booted yet")
        self.touch("a.end")
        self.there("calls")

    def test_a_killed_holder_leaves_no_slot_to_join(self):
        self.job(f"xcrun simctl boot {self.A}; touch $T/up; {self.WAIT.format('go')} {self.BUILD.format('b')}")
        self.there("up")
        holder = int(re.search(r"^slot 1, held for .*?: pid (\d+)", self.status(), re.M)[1])
        os.kill(holder, signal.SIGKILL)
        self.free()
        self.touch("go")
        self.there("b.on")
        self.assertRegex(self.status(), r"slot 1, held for .*?: pid \d+ since .*: sh -c")

    def test_a_simulator_named_not_numbered(self):
        self.job(f"xcrun simctl boot 'iPhone 17 (example)'; touch $T/up; {self.WAIT.format('go')} xcrun simctl shutdown {self.A}; {self.WAIT.format('end')}")
        self.there("up")
        self.looked()
        self.assertIn("simulator iPhone 17 (example)", self.status())
        self.touch("go")
        self.free()

    def test_which_simctl_commands_take_a_slot(self):
        held = lambda: "slot 1, held" in self.status()
        for args in ("list devices", f"bootstatus {self.A}", f"bootstatus {self.A} -d", f"shutdown {self.A}", f"install {self.A} boot",
                     f"launch {self.A} dev.example.app -b", "--set /example list", "help boot", "boot"):
            self.assertEqual(self.job(f"xcrun simctl {args}").wait(60), 0)
            self.assertFalse(held(), args)
        for args in (f"boot {self.A}", f"bootstatus {self.A} -b", f"bootstatus {self.A} -bd", f"--set /example boot {self.A}"):
            p = self.job(f"xcrun simctl {args}; touch $T/up; {self.WAIT.format('end')}")
            self.there("up")
            self.assertTrue(held(), args)
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()
            self.touch(f"off.{self.A}")
            self.free()
            (self.temp / "up").unlink()

    def test_inside_a_slot_a_boot_takes_no_other(self):
        p = self.job(f"mac-build sh -c 'xcrun simctl boot {self.A} && xcodebuild test'")
        self.assertEqual(p.wait(60), 0)
        self.assertIn(f"xcrun slot=1 simctl boot {self.A}", self.calls())


class Device(Base):
    A = "00008120-000A1B2C3D4E5F60"
    B = "00008101-000A1B2C3D4E5F61"

    def setUp(self):
        super().setUp()
        lst = self.temp / "list"
        lst.write_text(f"Name  Identifier  State\nexample-phone-a  {self.A}  connected\nexample-phone-b  {self.B}  connected\n")
        self.env.update(MAC_DEVICE_DIR=str(self.temp / "devices"), MAC_DEVICE_LIST=f"cat {lst}", MAC_DEVICE_NOW="1000000")

    def dev(self, *args, now=None):
        env = dict(self.env, MAC_DEVICE_NOW=str(now)) if now else self.env
        return self.run_(BIN / "mac-device", *args, env=env)

    def test_take_blocks_others_and_release_frees(self):
        self.assertEqual(self.dev("take", self.A, "--owner", "one", "--minutes", "30").returncode, 0)
        r = self.dev("take", "phone-a", "--owner", "two", "--minutes", "30")
        self.assertEqual(r.returncode, 1)
        self.assertIn("held by one", r.stderr)
        self.assertEqual(self.dev("take", self.B, "--owner", "two", "--minutes", "30").returncode, 0)
        status = self.dev("--status").stdout
        self.assertIn(f"{self.A} (example-phone-a): held by one", status)
        self.assertIn("30 min left", status)
        self.assertEqual(self.dev("release", self.A, "--owner", "one").returncode, 0)
        self.assertIn(f"{self.A} (example-phone-a): free", self.dev("--status").stdout)
        self.assertEqual(self.dev("take", self.A, "--owner", "two", "--minutes", "5").returncode, 0)

    def test_only_the_holder_releases(self):
        self.dev("take", self.A, "--owner", "one", "--minutes", "30")
        r = self.dev("release", self.A, "--owner", "two")
        self.assertEqual(r.returncode, 1)
        self.assertIn("held by one", self.dev("--status").stdout)

    def test_a_claim_expires_on_its_own(self):
        self.dev("take", self.A, "--owner", "one", "--minutes", "10")
        self.assertEqual(self.dev("take", self.A, "--owner", "two", "--minutes", "5", now=1000000 + 599).returncode, 1)
        self.assertIn("free", self.dev("--status", now=1000000 + 600).stdout.splitlines()[0])
        self.assertEqual(self.dev("take", self.A, "--owner", "two", "--minutes", "5", now=1000000 + 600).returncode, 0)
        self.assertIn("held by two", self.dev("--status", now=1000000 + 601).stdout)

    def test_the_holder_renews_and_the_cap_holds(self):
        self.dev("take", self.A, "--owner", "one", "--minutes", "10")
        self.assertEqual(self.dev("take", self.A, "--owner", "one", "--minutes", "60", now=1000300).returncode, 0)
        self.assertIn("60 min left", self.dev("--status", now=1000300).stdout)
        self.assertEqual(self.dev("take", self.A, "--owner", "one", "--minutes", "241").returncode, 2)

    def test_every_name_for_a_phone_is_one_claim(self):
        # devicectl with --columns UDID lists the CoreDevice identifier and the hardware UDID (Apple's own example).
        core = "6A2F1B6C-0E3D-4A57-9C1B-2D8E7F6A5B4C"
        lst = self.temp / "list-udid"
        lst.write_text(f"Name  Hostname  Identifier  State  Model  UDID\n"
                       f"example-phone-a  phone-a.local  {core}  connected  iPhone 14 Pro Max  {self.A}\n")
        self.env["MAC_DEVICE_LIST"] = f"cat {lst}"
        self.assertEqual(self.dev("take", "phone-a", "--owner", "one", "--minutes", "30").returncode, 0)
        for name in (self.A, core, core.lower(), "example-phone-a"):
            r = self.dev("take", name, "--owner", "two", "--minutes", "30")
            self.assertEqual(r.returncode, 1, name)
            self.assertIn("held by one", r.stderr)
        self.assertEqual(sorted(p.name for p in (self.temp / "devices").iterdir() if not p.name.startswith(".")),
                         [self.A], "one claim file, keyed by the UDID")
        self.assertEqual(self.dev("release", core, "--owner", "one").returncode, 0)
        self.assertIn(f"{self.A} (example-phone-a): free", self.dev("--status").stdout)

    def test_an_unknown_name_is_refused(self):
        self.assertEqual(self.dev("take", "no-such", "--owner", "one", "--minutes", "5").returncode, 2)


class Lease(Base):
    def lease(self, *args, **kw):
        return self.run_(BIN / "mac-lease", *args, **kw)

    def test_take_check_release(self):
        self.assertEqual(self.lease("status").stdout, "free\n")
        self.assertEqual(self.lease("take", "astryx").returncode, 0)
        self.assertEqual(self.lease("check", "astryx").returncode, 0)
        other = self.lease("check", "asc-key")
        self.assertEqual(other.returncode, 75)
        self.assertIn("held by astryx", other.stderr)
        self.assertEqual(self.lease("take", "asc-key").returncode, 75)
        self.assertEqual(self.lease("release", "asc-key").returncode, 75, "only the holder releases")
        self.assertEqual(self.lease("release", "astryx").returncode, 0)
        self.assertEqual(self.lease("take", "asc-key").returncode, 0)

    def test_expiry_frees_it(self):
        self.lease("take", "short", "--ttl", "1")
        time.sleep(1.5)
        self.assertEqual(self.lease("status").stdout, "free\n")

    def test_run_holds_it_for_the_command_and_releases_after(self):
        r = self.lease("run", "job", "--", "sh", "-c", 'echo "$MAC_LEASE"; exit 3')
        self.assertEqual((r.returncode, r.stdout), (3, "job\n"))
        self.assertEqual(self.lease("status").stdout, "free\n")

    @staticmethod
    def stop_run_group(wrapper):
        try:
            os.killpg(wrapper.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        wrapper.wait(timeout=5)

    def start_leased_command(self, name, ttl="600"):
        pid_file = self.temp / f"{name}.pid"
        wrapper = subprocess.Popen([
            str(BIN / "mac-lease"), "run", name, "--ttl", ttl, "--", "sh", "-c",
            'printf "%s\\n" "$$" > "$1"; exec sleep 30', "leased", str(pid_file),
        ], env=self.env, start_new_session=True)
        self.addCleanup(self.stop_run_group, wrapper)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if pid_file.exists() and (pid := pid_file.read_text().strip()):
                return wrapper, int(pid)
            self.assertIsNone(wrapper.poll(), "the run exited before its command started")
            time.sleep(0.02)
        self.fail("the leased command did not start")

    def test_a_dead_command_releases_its_run_lease_and_preserves_signal_status(self):
        wrapper, pid = self.start_leased_command("crashy")
        self.assertIn(f"while pid {pid} runs", self.lease("status").stdout)
        os.kill(pid, signal.SIGTERM)
        self.assertEqual(wrapper.wait(timeout=5), 128 + signal.SIGTERM)
        self.assertEqual(self.lease("status").stdout, "free\n")

    def test_a_runs_lease_outlives_its_ttl_while_the_command_runs(self):
        # A screen tour can run past the old 600 s ttl without releasing the desktop.
        wrapper, pid = self.start_leased_command("long", ttl="1")
        time.sleep(1.2)
        self.assertIn(f"while pid {pid} runs", self.lease("status").stdout)
        self.assertEqual(self.lease("take", "other").returncode, 75)
        os.kill(pid, signal.SIGTERM)
        self.assertEqual(wrapper.wait(timeout=5), 128 + signal.SIGTERM)
        self.assertEqual(self.lease("status").stdout, "free\n")

    def test_a_commands_lease_survives_the_wrapper_being_killed(self):
        wrapper, pid = self.start_leased_command("orphan")
        wrapper.kill()
        wrapper.wait(timeout=5)
        os.kill(pid, 0)
        self.assertIn(f"while pid {pid} runs", self.lease("status").stdout)
        self.assertEqual(self.lease("run", "other", "--", "true").returncode, 75)

    def test_an_exited_command_frees_the_lease_even_before_its_wrapper_reaps_it(self):
        wrapper, pid = self.start_leased_command("unreaped")
        os.kill(wrapper.pid, signal.SIGSTOP)
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if self.lease("status").stdout == "free\n":
                break
            time.sleep(0.02)
        self.assertEqual(self.lease("take", "next").returncode, 0)

    def test_a_denied_run_never_starts_its_command(self):
        self.assertEqual(self.lease("take", "holder").returncode, 0)
        marker = self.temp / "ran"
        self.assertEqual(self.lease("run", "other", "--", "touch", marker).returncode, 75)
        self.assertFalse(marker.exists())

    def test_wait_takes_it_once_released(self):
        self.lease("take", "first", "--ttl", "2")
        start = time.time()
        self.assertEqual(self.lease("take", "second", "--wait", "10").returncode, 0)
        self.assertGreater(time.time() - start, 1)

    def test_names_are_checked(self):
        self.assertEqual(self.lease("take", "bad name").returncode, 2)

    def run_bg(self, name, *args):
        return subprocess.Popen([str(BIN / "mac-lease"), "run", name, *args], env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def test_a_second_run_of_the_same_name_waits(self):
        # Two jobs under one name ran at once: the second run "renewed" the first's lease.
        first = self.run_bg("job", "--", "sleep", "3")
        time.sleep(0.6)
        r = self.lease("run", "job", "--", "true")
        self.assertEqual(r.returncode, 75, "a live run's lease is not taken again by name")
        self.assertIn("held by job", r.stderr)
        start = time.time()
        self.assertEqual(self.lease("run", "job", "--wait", "15", "--", "true").returncode, 0)
        self.assertGreater(time.time() - start, 1.5, "it waited for the first run")
        first.wait(timeout=10)

    def test_killing_a_second_run_leaves_the_first_ones_lease(self):
        first, child = self.start_leased_command("job")
        marker = self.temp / "second-ran"
        second = self.run_bg("job", "--wait", "30", "--", "touch", marker)
        time.sleep(0.6)
        second.kill()
        second.communicate(timeout=5)
        self.assertFalse(marker.exists(), "a killed waiter cannot let its command start")
        self.assertIn(f"while pid {child} runs", self.lease("status").stdout)
        r = self.lease("release", "job")
        self.assertEqual(r.returncode, 75, "a command's lease cannot be released by name")
        self.assertIn(f"while pid {child} runs", self.lease("status").stdout)
        os.kill(child, signal.SIGTERM)
        self.assertEqual(first.wait(timeout=5), 128 + signal.SIGTERM)
        self.assertEqual(self.lease("status").stdout, "free\n")

    def test_a_take_lease_is_renewed_and_released_by_name_and_a_run_under_it_leaves_it(self):
        self.assertEqual(self.lease("take", "mine", "--ttl", "2").returncode, 0)
        self.assertEqual(self.lease("take", "mine", "--ttl", "60").returncode, 0, "renewed across calls")
        time.sleep(2.5)
        self.assertIn("mine (", self.lease("status").stdout, "the renewal's ttl")
        record = self.state / "mac-lease" / "lease"
        original = record.read_bytes()
        self.assertEqual(self.lease("run", "mine", "--ttl", "1", "--", "true").returncode, 0, "a run under one's own take")
        self.assertEqual(record.read_bytes(), original, "the run did not shorten or extend the manual lease")
        self.assertIn("mine (", self.lease("status").stdout, "the run left the take's lease held")
        self.assertEqual(self.lease("release", "mine").returncode, 0)
        self.assertEqual(self.lease("status").stdout, "free\n")

    def test_a_recycled_pid_does_not_keep_a_previous_run_held(self):
        self.lease("status")
        now = int(time.time())
        (self.state / "mac-lease" / "lease").write_text(
            f"previous\t{now + 600}\t{os.getpid()}\t{now}\tMon Jan 1 00:00:00 2001\n"
        )
        self.assertEqual(self.lease("status").stdout, "free\n")
        self.assertEqual(self.lease("take", "next").returncode, 0)

    def waiter(self, name, wait="30"):
        return subprocess.Popen([str(BIN / "mac-lease"), "take", name, "--wait", wait, "--ttl", "60"], env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def test_waiters_are_served_first_come_first_served(self):
        # Polling, whichever waiter looked first after a release won: one that had waited an hour lost to one
        # that came a second ago. Now the oldest live ticket gets a free lease.
        for _ in range(3):
            self.lease("take", "holder")
            early = self.waiter("early")
            time.sleep(0.6)
            late = self.waiter("late")
            time.sleep(0.6)
            self.assertEqual(self.lease("release", "holder").returncode, 0)
            self.assertEqual(early.wait(timeout=10), 0)
            self.assertIn("early", self.lease("status").stdout)
            self.assertIsNone(late.poll(), "the later waiter still waits")
            self.lease("release", "early")
            self.assertEqual(late.wait(timeout=10), 0)
            self.lease("release", "late")

    def test_a_take_that_does_not_wait_gets_no_lease_while_others_are_queued(self):
        self.lease("take", "holder")
        queued = self.waiter("queued")
        time.sleep(0.6)
        r = self.lease("take", "jumper")
        self.assertEqual(r.returncode, 75)
        self.assertIn("1 queued before you", r.stderr)
        self.lease("release", "holder")
        self.assertEqual(queued.wait(timeout=10), 0)
        self.lease("release", "queued")
        self.assertEqual(self.lease("take", "jumper").returncode, 0, "free and nobody queued")

    def test_a_dead_waiters_ticket_does_not_hold_the_queue(self):
        self.lease("take", "holder")
        gone = self.waiter("gone")
        self.addCleanup(lambda: (gone.kill(), gone.communicate(timeout=5)))
        time.sleep(0.6)
        gone.kill()
        # Inspect without poll() or wait(): the waiting process has exited but its PID still exists.
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            state = subprocess.check_output(["/bin/ps", "-p", str(gone.pid), "-o", "stat="], text=True)
            if state.strip().startswith("Z"):
                break
            time.sleep(0.02)
        self.assertTrue(state.strip().startswith("Z"), "the waiter was not reaped")
        self.lease("release", "holder")
        self.assertEqual(self.lease("take", "next").returncode, 0)

    def test_a_waiter_that_gives_up_leaves_the_queue(self):
        self.lease("take", "holder", "--ttl", "60")
        r = self.lease("take", "brief", "--wait", "1")
        self.assertEqual(r.returncode, 75)
        self.lease("release", "holder")
        self.assertEqual(self.lease("take", "next").returncode, 0)
        self.assertEqual(os.listdir(self.state / "mac-lease" / "queue"), [])

    def test_a_stopped_waiters_ticket_expires_at_its_deadline(self):
        self.assertEqual(self.lease("take", "holder").returncode, 0)
        parked = self.waiter("parked", "3")
        self.addCleanup(lambda: (parked.kill(), parked.communicate(timeout=5)))
        queue = self.state / "mac-lease" / "queue"
        until = time.monotonic() + 2
        tickets = []
        while not tickets and time.monotonic() < until:
            tickets = [p for p in queue.glob("*-parked") if p.stat().st_size]
            if not tickets:
                time.sleep(0.02)
        self.assertEqual(len(tickets), 1)
        deadline = int(tickets[0].read_text())
        os.kill(parked.pid, signal.SIGSTOP)
        self.assertEqual(self.lease("release", "holder").returncode, 0)
        time.sleep(max(0, deadline - time.time()) + 0.15)
        self.assertIsNone(parked.poll(), "the stopped waiter is still alive")
        self.assertEqual(self.lease("take", "next").returncode, 0)
        self.assertFalse(tickets[0].exists())


class Peekaboo(Base):
    def setUp(self):
        super().setUp()
        cli = self.temp / "cli"
        cli.write_text('#!/bin/sh\necho "cli $*"\n')
        cli.chmod(0o755)
        self.env.update(PEEKABOO_CLI=str(cli), MAC_LEASE_BIN=str(BIN / "mac-lease"), MAC_LEASE_WAIT="2")

    def test_looking_never_waits_and_driving_waits_for_another_sessions_lease(self):
        self.run_(BIN / "mac-lease", "take", "someone")
        self.assertEqual(self.run_(BIN / "peekaboo", "see", "--mode", "screen").stdout, "cli see --mode screen\n")
        r = self.run_(BIN / "peekaboo", "click", "Allow")
        self.assertEqual(r.returncode, 75)
        self.assertIn("held by someone", r.stderr)
        mine = dict(self.env, MAC_LEASE="someone")
        self.assertEqual(self.run_(BIN / "peekaboo", "click", "Allow", env=mine).stdout, "cli click Allow\n")
        self.run_(BIN / "mac-lease", "release", "someone")
        self.assertEqual(self.run_(BIN / "peekaboo", "type", "x").stdout, "cli type x\n")


@unittest.skipUnless(shutil.which("zsh"), "needs zsh")
class ZshEnv(Base):
    """The managed ~/.zshenv block wins in a non-interactive zsh, whatever the file did before it."""

    def setUp(self):
        super().setUp()
        self.zshenv = self.temp / ".zshenv"
        self.local = self.temp / ".local" / "bin"
        self.local.mkdir(parents=True)
        self.system = self.temp / "usr-bin"
        self.system.mkdir()
        for d in (self.local, self.system):
            for tool in ("swift", "xcodebuild", "xcrun"):
                (d / tool).write_text("#!/bin/sh\n")
                (d / tool).chmod(0o755)

    def set_(self, *args):
        subprocess.run(["sh", str(ROOT / "scripts" / "mac" / "set-zshenv.sh"), str(self.zshenv), *args],
                       env=self.env, check=True, capture_output=True, text=True)

    def selected_developer(self, *zsh_args, **env):
        shell_env = {"HOME": str(self.temp), "ZDOTDIR": str(self.temp), "PATH": "/usr/bin:/bin", **env}
        return subprocess.check_output(["zsh", *zsh_args, "-c", 'print -r -- "${DEVELOPER_DIR-unset}"'],
                                       env=shell_env, text=True).rstrip("\n")

    def test_mini_defaults_to_the_probed_xcode_and_preserves_toolchain_overrides(self):
        contents = self.temp / "Applications/Xcode.app/Contents"
        developer = contents / "Developer"
        tool = developer / "usr/bin/xcodebuild"
        tool.parent.mkdir(parents=True)
        version = contents / "version.plist"
        version.write_text("27B52")
        tool.write_text('''#!/bin/sh
[ "$DEVELOPER_DIR" = "$HOME/Applications/Xcode.app/Contents/Developer" ] || exit 1
echo "$*" >> "$HOME/checks"
if [ "$*" = -checkFirstLaunchStatus ] && [ -f "$HOME/updating" ]; then
    echo "upgrade in progress" > "$DEVELOPER_DIR/../version.plist"
fi
case "$*" in
    "-license check") test -f "$HOME/licensed" ;;
    "-checkFirstLaunchStatus") test -f "$HOME/initialized" ;;
    *) exit 1 ;;
esac
''')
        tool.chmod(0o755)
        for marker in ("initialized", "licensed"):
            (self.temp / marker).touch()
        self.set_()
        self.assertEqual(self.selected_developer(), "unset", "the desktop profile keeps its own selection")
        self.assertFalse((self.temp / "checks").exists())
        self.set_("--build-only")
        for args in ((), ("-i",)):
            self.assertEqual(self.selected_developer(*args), str(developer))
        for override in ("/other/Xcode.app/Contents/Developer", ""):
            self.assertEqual(self.selected_developer(DEVELOPER_DIR=override), override)
        self.assertEqual((self.temp / "checks").read_text().splitlines(), ["-license check", "-checkFirstLaunchStatus"],
                         "no readiness probes run at shell startup")
        version.write_text("new build")
        self.assertEqual(self.selected_developer(), "unset")
        self.set_("--build-only")
        self.assertEqual(self.selected_developer(), str(developer))
        updating = self.temp / "updating"
        updating.touch()
        self.set_("--build-only")
        self.assertEqual(self.selected_developer(), "unset", "a build replaced during the probes was not validated")
        updating.unlink()
        for marker in ("initialized", "licensed"):
            (self.temp / marker).unlink()
            self.set_("--build-only")
            self.assertEqual(self.selected_developer(), "unset", f"fallback when {marker} is missing")
            (self.temp / marker).touch()
        self.set_("--build-only")
        tool.unlink()
        self.assertEqual(self.selected_developer(), "unset")
        self.set_("--build-only")
        self.assertEqual(self.selected_developer(), "unset")

    def nice_of_a_shell(self, **env):
        shell_env = {"HOME": str(self.temp), "ZDOTDIR": str(self.temp), "PATH": "/usr/bin:/bin", **env}
        return int(subprocess.check_output(["zsh", "-c", "ps -o nice= -p $$"], env=shell_env, text=True))

    def test_on_the_mini_work_started_over_ssh_runs_at_nice_10_and_nothing_else_changes(self):
        base = int(subprocess.check_output(["ps", "-o", "nice=", "-p", str(os.getpid())], text=True))
        if base > 10:
            self.skipTest("the test runner itself runs above nice 10")
        self.set_("--build-only")
        self.assertEqual(self.nice_of_a_shell(SSH_CONNECTION="198.51.100.7 50000 192.0.2.1 22"), 10)
        self.assertEqual(self.nice_of_a_shell(), base, "a shell not started over SSH (launchd, the desktop) keeps its priority")
        self.set_()
        self.assertNotIn("renice", self.zshenv.read_text(), "only the mini lowers its SSH work")
        self.assertEqual(self.nice_of_a_shell(SSH_CONNECTION="198.51.100.7 50000 192.0.2.1 22"), base)

    def resolved(self):
        # As an SSH command runs: non-interactive, non-login zsh, which reads only ~/.zshenv.
        env = {"HOME": str(self.temp), "PATH": f"{self.system}:/usr/bin:/bin", "ZDOTDIR": str(self.temp)}
        r = subprocess.run(["zsh", "-c", "command -v swift xcodebuild xcrun"], capture_output=True, text=True,
                           env=env, check=True)
        return r.stdout.split()

    def test_a_file_that_appends_local_bin_after_usr_bin_still_gets_the_shims_first(self):
        # The case a "does it mention .local/bin" check let through: appended, and mentioned in a comment.
        self.zshenv.write_text('# tools live in ~/.local/bin\nexport FOO=1\npath+=("$HOME/.local/bin")\n')
        self.assertEqual(self.resolved()[0], str(self.system / "swift"), "precondition: /usr/bin first")
        self.set_()
        self.assertEqual(self.resolved(), [str(self.local / t) for t in ("swift", "xcodebuild", "xcrun")])
        text = self.zshenv.read_text()
        self.assertTrue(text.startswith("# tools live in ~/.local/bin\nexport FOO=1\n"), "the rest is kept")
        self.assertTrue(text.rstrip("\n").endswith("# <<< mac-setup <<<"), "the block is last")

    def test_rerun_is_a_no_op_and_an_old_block_is_replaced_in_place_and_moved_last(self):
        self.zshenv.write_text("export A=1\n")
        self.set_()
        once = self.zshenv.read_text()
        self.set_()
        self.assertEqual(self.zshenv.read_text(), once)
        self.assertEqual(once.count("# >>> mac-setup >>>"), 1)
        # A stale block in the middle, with user lines after it that push /usr/bin back in front.
        stale = once.replace("typeset -U path", "# old body\ntypeset -U path")
        self.zshenv.write_text(stale + 'path=("%s" $path)\n' % self.system)
        self.set_()
        text = self.zshenv.read_text()
        self.assertEqual(text.count("# >>> mac-setup >>>"), 1)
        self.assertNotIn("# old body", text)
        self.assertTrue(text.rstrip("\n").endswith("# <<< mac-setup <<<"))
        self.assertEqual(self.resolved()[0], str(self.local / "swift"))

    def test_a_missing_file_is_created(self):
        self.set_()
        self.assertEqual(self.resolved()[0], str(self.local / "swift"))


class PeekabooInstall(unittest.TestCase):
    """scripts/mac/peekaboo-install.sh with the macOS tools stubbed: pinned, verified, idempotent, never swaps a
    running app unless asked, and cli-current follows the installed app."""

    SCRIPT = ROOT / "scripts" / "mac" / "peekaboo-install.sh"

    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="peekaboo-install-"))
        self.addCleanup(shutil.rmtree, self.temp, True)
        self.home = self.temp / "home"
        self.home.mkdir()
        self.stubs = self.temp / "stubs"
        self.stubs.mkdir()
        self.releases = self.temp / "releases"
        self.releases.mkdir()
        self.log = self.temp / "calls.log"
        self.running = self.temp / "running"
        self.team = self.temp / "team"
        self.team.write_text("FWJYW4S8P8\n")
        text = self.SCRIPT.read_text()
        self.version = re.search(r"^VERSION=(\S+)$", text, re.M).group(1)
        # The release payloads, built here: the app zip and the CLI tarball, laid out as the real ones are.
        app = self.temp / "build" / "Peekaboo.app" / "Contents"
        (app / "MacOS").mkdir(parents=True)
        (app / "MacOS" / "Peekaboo").write_text("app\n")
        (app / "Info.plist").write_text(self.version + "\n")
        zip_path = self.releases / f"Peekaboo-{self.version}.app.zip"
        with zipfile.ZipFile(zip_path, "w") as z:
            for p in sorted((self.temp / "build").rglob("*")):
                z.write(p, p.relative_to(self.temp / "build"))
        cli = self.temp / "cli" / "peekaboo-macos-arm64"
        cli.mkdir(parents=True)
        (cli / "peekaboo").write_text("#!/bin/sh\necho cli\n")
        (cli / "peekaboo").chmod(0o755)
        (cli / "VERSION").write_text(self.version + "\n")
        tgz = self.releases / "peekaboo-macos-arm64.tar.gz"
        subprocess.run(["tar", "-czf", str(tgz), "-C", str(self.temp / "cli"), "peekaboo-macos-arm64"], check=True)
        # The script, with its pins pointed at those payloads (the real pins are checked in Files below).
        sums = {n: hashlib.sha256((self.releases / n).read_bytes()).hexdigest() for n in (zip_path.name, tgz.name)}
        text = re.sub(r"^APP_ZIP_SHA256=\S+$", "APP_ZIP_SHA256=" + sums[zip_path.name], text, flags=re.M)
        text = re.sub(r"^CLI_TGZ_SHA256=\S+$", "CLI_TGZ_SHA256=" + sums[tgz.name], text, flags=re.M)
        self.script = self.temp / "peekaboo-install.sh"
        self.script.write_text(text)
        log = shlex.quote(str(self.log))
        self.stub("curl", f'echo "curl $*" >> {log}\nurl=""; out=""\nwhile [ $# -gt 0 ]; do case "$1" in -o) out=$2; shift 2;; -*) shift;; *) url=$1; shift;; esac; done\n'
                          f'cp "{self.releases}/$(basename "$url")" "$out"')
        # --verify fails for any path listed in self.broken (a damaged install), passes otherwise.
        self.broken = self.temp / "broken"
        self.stub("codesign", f'case "$1" in -dv) echo "TeamIdentifier=$(cat {shlex.quote(str(self.team))})" >&2;; '
                              f'*) for a; do :; done; grep -qxF "$a" {shlex.quote(str(self.broken))} 2>/dev/null && exit 1; exit 0;; esac')
        self.stub("defaults", '[ -f "$2.plist" ] && head -1 "$2.plist"')
        self.stub("ditto", 'python3 -c "import sys, zipfile; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" "$3" "$4"')
        self.stub("pgrep", f'[ -e {shlex.quote(str(self.running))} ]')
        self.stub("pkill", f'echo "pkill $*" >> {log}; rm -f {shlex.quote(str(self.running))}')
        self.stub("launchctl", f'echo "launchctl $*" >> {log}')
        self.stub("open", f'echo "open $*" >> {log}')
        self.support = self.home / "Library" / "Application Support" / "Peekaboo"
        self.app = self.home / "Applications" / "Peekaboo.app"
        self.plist = self.home / "Library" / "LaunchAgents" / "com.ccgames.peekaboo.plist"

    def stub(self, name, body):
        p = self.stubs / name
        p.write_text("#!/bin/sh\n" + body + "\n")
        p.chmod(0o755)

    def run_(self, *args):
        env = {"HOME": str(self.home), "PATH": f"{self.stubs}:/usr/bin:/bin"}
        return subprocess.run(["sh", str(self.script), *args], capture_output=True, text=True, timeout=30, env=env)

    def calls(self):
        return self.log.read_text() if self.log.exists() else ""

    def files(self):
        return {str(p.relative_to(self.home)): (p.readlink() if p.is_symlink() else p.read_bytes() if p.is_file() else None)
                for p in sorted(self.home.rglob("*"))}

    def owners_mac(self):
        """The owner's Mac before this: app 4.4.0 running, its CLI, the hand-made LaunchAgent."""
        (self.app / "Contents").mkdir(parents=True)
        (self.app / "Contents" / "Info.plist").write_text("4.4.0\n")
        (self.support / "cli-4.4.0").mkdir(parents=True)
        (self.support / "cli-4.4.0" / "peekaboo").write_text("#!/bin/sh\n")
        (self.support / "cli-4.4.0" / "peekaboo").chmod(0o755)
        old = self.home / "Library" / "LaunchAgents" / "com.ejcampbell.peekaboo.plist"
        old.parent.mkdir(parents=True)
        old.write_text("hand-made\n")
        self.running.write_text("")

    def test_a_fresh_mac_gets_the_pinned_app_cli_and_agent_and_a_rerun_changes_nothing(self):
        r = self.run_()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.app / "Contents" / "Info.plist").read_text().strip(), self.version)
        self.assertTrue((self.support / f"cli-{self.version}" / "peekaboo").is_file())
        self.assertEqual(os.readlink(self.support / "cli-current"), f"cli-{self.version}")
        plist = plistlib.loads(self.plist.read_bytes())
        self.assertEqual(plist["ProgramArguments"], ["/usr/bin/open", "-g", "-a", str(self.app)])
        self.assertEqual((plist["Label"], plist["RunAtLoad"], plist["LimitLoadToSessionType"]), ("com.ccgames.peekaboo", True, "Aqua"))
        self.assertIn("launchctl bootstrap gui/", self.calls())
        self.assertEqual(self.calls().count("curl "), 2)
        before, calls = self.files(), self.calls()
        r = self.run_()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.files(), before, "a rerun changes nothing")
        self.assertEqual(self.calls().count("curl "), 2, "and downloads nothing")
        self.assertNotIn("bootstrap", self.calls()[len(calls):].replace("launchctl print", ""), "nor reloads the agent")

    def test_an_installed_app_or_cli_whose_signature_no_longer_verifies_is_reinstalled(self):
        self.assertEqual(self.run_().returncode, 0)
        self.broken.write_text(f"{self.app}\n{self.support / f'cli-{self.version}' / 'peekaboo'}\n")
        r = self.run_()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"installed CLI {self.version}", r.stdout)
        self.assertIn(f"installed app {self.version}", r.stdout)
        self.assertEqual(self.calls().count("curl "), 4, "both downloaded again")

    def test_a_running_older_app_is_left_alone_and_the_wrapper_keeps_its_matching_cli(self):
        self.owners_mac()
        r = self.run_()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("is running; it stays", r.stderr)
        self.assertEqual((self.app / "Contents" / "Info.plist").read_text(), "4.4.0\n")
        self.assertNotIn("pkill", self.calls())
        self.assertTrue((self.support / f"cli-{self.version}" / "peekaboo").is_file(), "the new CLI is ready")
        self.assertEqual(os.readlink(self.support / "cli-current"), "cli-4.4.0", "but the wrapper keeps the app's own")
        self.assertFalse((self.home / "Library" / "LaunchAgents" / "com.ejcampbell.peekaboo.plist").exists())
        self.assertIn("launchctl bootout gui/", self.calls())
        self.assertTrue(self.plist.exists())

    def test_update_running_quits_swaps_and_reopens(self):
        self.owners_mac()
        r = self.run_("--update-running")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("pkill -f ^" + str(self.app) + "/Contents/MacOS/Peekaboo", self.calls())
        self.assertEqual((self.app / "Contents" / "Info.plist").read_text().strip(), self.version)
        backup = self.home / ".local" / "state" / "mac-setup" / "backups" / "Peekaboo.app" / "Contents" / "Info.plist"
        self.assertEqual(backup.read_text(), "4.4.0\n")
        self.assertEqual(os.readlink(self.support / "cli-current"), f"cli-{self.version}")
        self.assertIn("launchctl kickstart gui/", self.calls())

    def test_an_older_app_quit_before_the_update_is_started_after_it(self):
        self.owners_mac()
        self.running.unlink()  # the owner quit Peekaboo first, as the update path says
        r = self.run_()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.app / "Contents" / "Info.plist").read_text().strip(), self.version)
        self.assertNotIn("pkill", self.calls(), "nothing was running to quit")
        self.assertIn("launchctl kickstart gui/", self.calls(), "the new app is started")

    def test_a_download_that_does_not_match_its_pin_installs_nothing(self):
        with open(self.releases / "peekaboo-macos-arm64.tar.gz", "ab") as f:
            f.write(b"tampered")
        r = self.run_()
        self.assertEqual(r.returncode, 1)
        self.assertIn("did not match its pinned sha256", r.stderr)
        self.assertFalse(self.app.exists())
        self.assertEqual(list(self.support.iterdir()), [])

    def test_a_downloaded_cli_whose_signature_does_not_verify_is_refused(self):
        self.stub("codesign", f'case "$1" in -dv) echo "TeamIdentifier=$(cat {shlex.quote(str(self.team))})" >&2;; '
                              f'*) for a; do :; done; case "$a" in */peekaboo-macos-arm64/peekaboo) exit 1;; esac; exit 0;; esac')
        r = self.run_()
        self.assertEqual(r.returncode, 1)
        self.assertIn("the CLI's signature does not verify", r.stderr)
        self.assertFalse((self.support / f"cli-{self.version}").exists())

    def test_a_launchagent_that_cannot_load_fails_the_run(self):
        self.stub("launchctl", f'echo "launchctl $*" >> {shlex.quote(str(self.log))}; [ "$1" != bootstrap ] || exit 5')
        r = self.run_()
        self.assertEqual(r.returncode, 1)
        self.assertIn("could not load the LaunchAgent com.ccgames.peekaboo", r.stderr)

    def test_another_signer_is_refused(self):
        self.team.write_text("ABCDEFGHIJ\n")
        r = self.run_()
        self.assertEqual(r.returncode, 1)
        self.assertIn("not signed by FWJYW4S8P8", r.stderr)
        self.assertFalse(self.app.exists())


class ScratchCleanerInstall(Base):
    def setUp(self):
        super().setUp()
        self.stage = self.temp / "source"
        (self.stage / "bin").mkdir(parents=True)
        self.build_helper = self.stage / "bin/mac-build"
        self.build_helper.write_bytes((BIN / "mac-build").read_bytes())
        self.payload = self.stage / "bin/mac-artifact-clean"
        self.payload.write_text("import os\ndef volume_id(path): return os.environ['SCRATCH_UUID']\n")
        self.volume = self.temp.resolve() / "Scratch"
        self.volume.mkdir()
        self.volume_id = "173177ab-a223-40c5-a955-21506cc53942"
        self.domain = "gui/" + str(os.getuid())
        self.label = "com.ccgames.mac-artifact-clean"
        self.home = self.temp / "Mac user & work"
        self.plist = self.home / "Library" / "LaunchAgents" / (self.label + ".plist")
        self.pin = self.home / ".config/mac-setup/scratch-volume-uuid"
        self.launches = self.temp / "launches"
        launchctl = self.temp / "launchctl"
        launchctl.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALLS"\n'
            'case "$1:$2" in\n'
            '  print:"$DOMAIN"/*) test -e "$LOADED";;\n'
            '  bootout:"$DOMAIN"/*) test -z "${FAIL_BOOTOUT:-}" && rm "$LOADED";;\n'
            '  *) exit 87;;\nesac\n'
        )
        launchctl.chmod(0o755)
        self.env.update(HOME=str(self.home), PATH=str(self.temp) + os.pathsep + self.env["PATH"],
                        CALLS=str(self.launches), DOMAIN=self.domain, LOADED=str(self.temp / "loaded"),
                        SCRATCH_UUID=self.volume_id, MOUNTED="1")

    def install(self):
        driver = """
import os, runpy, sys
from pathlib import Path
from unittest.mock import patch
with patch.object(Path, "is_mount", return_value=os.environ["MOUNTED"] == "1"):
    runpy.run_path(sys.argv[1])["main"](Path(sys.argv[2]), Path(sys.argv[3]))
"""
        return self.run_("python3", "-c", driver, ROOT / "scripts/mac/install-artifact-cleaner.py",
                         self.stage, self.volume)

    def test_updates_the_remote_login_cleaner_and_build_gate_without_a_gui_job(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        cleaner = self.home / ".local/bin/mac-artifact-clean"
        self.assertFalse(self.plist.exists())
        self.assertEqual(cleaner.read_bytes(), self.payload.read_bytes())
        self.assertTrue(os.access(cleaner, os.X_OK))
        self.payload.write_text(self.payload.read_text() + "# new version\n")
        installed_build = self.home / ".local/bin/mac-build"
        with installed_build.open("rb") as previous:
            self.build_helper.write_bytes(self.build_helper.read_bytes() + b"# updated build gate\n")
            result = self.install()
            self.assertNotEqual(os.fstat(previous.fileno()).st_ino, installed_build.stat().st_ino)
        self.assertEqual(installed_build.read_bytes(), self.build_helper.read_bytes())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(cleaner.read_bytes(), self.payload.read_bytes())
        self.assertFalse(self.launches.exists())

    def test_missing_or_symlinked_mount_never_enrolls_or_creates_a_login_agent(self):
        self.env["MOUNTED"] = "0"
        self.assertIn("held", self.install().stdout)
        self.assertFalse(self.pin.exists())
        self.assertFalse(self.plist.exists())
        self.assertFalse(self.launches.exists())
        self.env["MOUNTED"] = "1"
        original = self.volume
        self.volume = self.temp / "fake-mount"
        self.volume.symlink_to(original, target_is_directory=True)
        self.assertIn("held", self.install().stdout)
        self.assertFalse(self.pin.exists())
        self.volume = original
        self.assertEqual(self.install().returncode, 0)
        self.assertEqual(self.pin.read_text(), self.volume_id + "\n")
        self.assertFalse(self.plist.exists())

    def test_existing_pin_accepts_case_and_never_changes_on_replacement(self):
        self.pin.parent.mkdir(parents=True)
        original = self.volume_id.upper() + "\n"
        self.pin.write_text(original)
        self.env["SCRATCH_UUID"] = "3b4a366f-2741-4273-bf8a-b457cf96aa59"
        self.assertIn("does not match", self.install().stdout)
        self.assertEqual(self.pin.read_text(), original)
        self.assertFalse(self.plist.exists())
        self.assertFalse(self.launches.exists())
        self.env["SCRATCH_UUID"] = self.volume_id
        self.assertEqual(self.install().returncode, 0)
        self.assertFalse(self.plist.exists())
        self.assertEqual(self.pin.read_text(), original)

    def test_upgrade_retires_only_the_legacy_job_even_with_the_drive_disconnected(self):
        self.plist.parent.mkdir(parents=True)
        self.plist.write_text("legacy job")
        other = self.plist.with_name("other.plist")
        other.touch()
        Path(self.env["LOADED"]).touch()
        self.env["MOUNTED"] = "0"
        self.env["FAIL_BOOTOUT"] = "1"
        self.assertNotEqual(self.install().returncode, 0)
        self.assertTrue(self.plist.exists())
        del self.env["FAIL_BOOTOUT"]
        self.assertEqual(self.install().returncode, 0)
        self.assertFalse(self.plist.exists())
        self.assertTrue(other.exists())
        self.assertEqual(self.launches.read_text().splitlines()[-1], f"bootout {self.domain}/{self.label}")


class Files(unittest.TestCase):
    def test_syntax(self):
        for f in (BIN / "mac-build-shim", BIN / "peekaboo", ROOT / "scripts" / "mac" / "set-zshenv.sh",
                  ROOT / "scripts" / "mac" / "peekaboo-install.sh"):
            subprocess.run(["sh", "-n", str(f)], check=True)
        for f in ("mac-lease", "mac-build", "mac-device"):
            subprocess.run(["perl", "-c", str(BIN / f)], check=True, capture_output=True)
        if shutil.which("zsh"):
            for f in (BIN / "mac-gui", ROOT / "scripts" / "mac" / "install.zsh"):
                subprocess.run(["zsh", "-n", str(f)], check=True)
        subprocess.run(["bash", "-n", str(ROOT / "scripts" / "mac-setup.sh")], check=True)

    def test_the_setup_script_ships_every_tool(self):
        setup = (ROOT / "scripts" / "mac-setup.sh").read_text()
        install = (ROOT / "scripts" / "mac" / "install.zsh").read_text()
        for f in sorted(p.name for p in BIN.iterdir() if p.is_file()):
            self.assertIn(f"bin/{f}", setup)
            self.assertIn(f, install)
        self.assertIn('/bin/sh "$src/peekaboo-install.sh" --update-running', install)
        self.assertIn('/bin/sh "$src/peekaboo-install.sh"\n', install)
        self.assertIn('"$src/set-zshenv.sh" "$HOME/.zshenv"', install)
        self.assertNotIn("grep -q '\\.local/bin'", install, "no mention-based check decides the PATH")

    def test_setup_selects_the_tools_for_each_host(self):
        setup = ROOT / "scripts" / "mac-setup.sh"
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            ssh = dest / "ssh"
            ssh.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$OUT/args"\ncat > "$OUT/files.tar"\n')
            ssh.chmod(0o755)
            env = dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"], OUT=tmp)
            agy = {"antigravity-install.sh", "antigravity-models.md", "antigravity-owner-models.pl"}
            hook = {"claude-allow-bash-hook.py", "claude-allow-bash-hook.pl"}  # the owner's Macs only
            build = {"install.zsh", "set-zshenv.sh", "bin/mac-build", "bin/mac-build-shim", "bin/mac-device"}
            desktop = {"peekaboo-install.sh", "bin/mac-gui", "bin/mac-lease", "bin/peekaboo", "bin/mac-agents-md",
                       "mac-AGENTS.md"}
            member = desktop - {"mac-AGENTS.md"} | {"member-mac-AGENTS.md"}
            air = desktop - {"mac-AGENTS.md"} | {"air-AGENTS.md"}
            cleaner = {"install-artifact-cleaner.py", "bin/mac-artifact-clean"}
            mini = {"ios-toolchain.zsh", "mini-AGENTS.md", "bin/mac-agents-md", "xcode-setup"}
            for args, names, flag in [
                (["mini"], build | mini | agy | hook, "--build-only"),
                ([], build | desktop | cleaner | agy | hook, ""),
                (["mac", "--artifact-cleaner-only"], cleaner | {"bin/mac-build"}, ""),
                (["colton-mac", "--update-peekaboo"], build | member | agy, "--update-peekaboo"),
                (["colin-mac"], build | member | agy, ""),
                (["air"], build | air | agy | hook, ""),
                (["skevh-mac"], build | member, ""),
            ]:
                subprocess.run([str(setup), *args], env=env, check=True)
                with tarfile.open(dest / "files.tar") as archive:
                    self.assertEqual(set(archive.getnames()), names)
                remote = (dest / "args").read_text().splitlines()
                self.assertEqual(remote[-2], args[0] if args else "mac")
                self.assertIn(f'"$d" {flag};', remote[-1])
                if "--artifact-cleaner-only" in args:
                    self.assertIn('/usr/bin/python3 "$d/install-artifact-cleaner.py"', remote[-1])
                    self.assertNotIn("install.zsh", remote[-1])
            (dest / "args").unlink()
            for args in (["mini", "--update-peekaboo"], ["mini", "--artifact-cleaner-only"],
                         ["colton-mac", "--artifact-cleaner-only"],
                         ["mac", "--update-peekaboo", "--artifact-cleaner-only"]):
                result = subprocess.run([str(setup), *args], env=env, capture_output=True)
                self.assertEqual(result.returncode, 2)
                self.assertFalse((dest / "args").exists())

    def test_peekaboo_is_pinned_to_the_release_and_the_wrapper_follows_cli_current(self):
        text = (ROOT / "scripts" / "mac" / "peekaboo-install.sh").read_text()
        def pin(name):
            return re.search(rf"^{name}=(\S+)", text, re.M).group(1)
        # v4.9.5 of openclaw/Peekaboo: its checksums.txt and SIGNING-MANIFEST.json.
        self.assertEqual(pin("VERSION"), "4.9.5")
        self.assertEqual(pin("TEAM"), "FWJYW4S8P8")
        self.assertEqual(pin("APP_ZIP_SHA256"), "d176301b0ef4b695c11cbdb8c0bdbbc71f47f866f76c734ddad8343ab5f93e38")
        self.assertEqual(pin("CLI_TGZ_SHA256"), "2f435c736459a3d30279835038fc7e67028875be837f467c87521ea14da3a9ee")
        self.assertIn("BASE=https://github.com/openclaw/Peekaboo/releases/download/v$VERSION", text)
        wrapper = (BIN / "peekaboo").read_text()
        self.assertIn('Peekaboo/cli-current/peekaboo"', wrapper)
        self.assertNotRegex(wrapper, r"cli-\d")

    def test_mac_gui_keeps_secrets_off_the_command_line(self):
        gui = (BIN / "mac-gui").read_text()
        self.assertIn("export -p", gui)
        self.assertIn("umask 077", gui)
        self.assertIn("launchctl asuser", gui)



@unittest.skipUnless(shutil.which("zsh"), "needs zsh")
class DeviceHealth(Base):
    """mac-device health (ejc3/aws#1366): a hung CoreDeviceService is restarted unless a phone is claimed, and reported,
    never as "no phone"; a phone unavailable for hours is flagged for a person."""

    UDID = "00008120-000A1B2C3D4E5F60"
    HUNG = "ERROR: Timed out waiting for CoreDeviceService to fully initialize. This is likely a bug in CoreDevice."
    LIST = "Name   Hostname   Identifier   State   Model   Reality"

    def setUp(self):
        super().setUp()
        self.devices = self.temp / "devices"
        self.log = self.temp / "health.log"
        self.calls = self.temp / "calls"
        # A stand-in for the per-user helper: a real process this test may kill, listed by the fake ps.
        self.helper = subprocess.Popen(["sleep", "60"])
        self.addCleanup(lambda: (self.helper.kill(), self.helper.wait()))
        ps = self.temp / "ps"
        ps.write_text(f"#!/bin/sh\necho '{self.helper.pid} {os.getuid()} /System/Library/CoreDevice/CoreDeviceService'\n"
                      f"echo '{self.helper.pid + 99999} {os.getuid()} /usr/libexec/CoreDeviceServiceHelper'\n"
                      f"echo '{self.helper.pid + 99998} {os.getuid() + 1} /x/CoreDeviceService'\n")
        ps.chmod(0o755)
        self.env.update(MAC_DEVICE_DIR=str(self.devices), MAC_DEVICE_PS=str(ps), MAC_DEVICE_LOG=str(self.log),
                        MAC_DEVICE_HEALTH_SETTLE="0", MAC_DEVICE_NOW="1000000")

    def devicectl(self, *outputs):
        """A fake listing that prints outputs[n] on its n-th call (the last one from then on)."""
        fake = self.temp / "devicectl"
        script = ["#!/bin/sh", f"n=$(wc -l < {self.calls} 2>/dev/null || echo 0); echo x >> {self.calls}"]
        for i, out in enumerate(outputs):
            cond = "true" if i == len(outputs) - 1 else f'[ "$n" -eq {i} ]'
            script.append(f"if {cond}; then cat <<'OUT'\n{out}\nOUT\nexit 0; fi")
        fake.write_text("\n".join(script) + "\n")
        fake.chmod(0o755)
        self.env["MAC_DEVICE_LIST"] = str(fake)

    def health(self, now=1000000, **env):
        r = self.run_(BIN / "mac-device", "health", env=dict(self.env, MAC_DEVICE_NOW=str(now), **env))
        self.assertEqual(r.stderr, "", "no Perl warnings")
        return r

    def phone(self, state="connected"):
        return f"{self.LIST}\nexample-phone   example.local   {self.UDID}   {state}   iPhone (iPhone15,3)   physical"

    def test_a_hung_service_is_restarted_by_its_pid_and_listed_again(self):
        self.devicectl(self.HUNG, self.phone())
        r = self.health()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNotNone(self.helper.wait(timeout=5), "the helper's pid was killed")
        self.assertIn("device service was hung and was restarted at", r.stdout)
        self.assertIn("example-phone", r.stdout)
        log = self.log.read_text()
        self.assertIn(f"killed pid {self.helper.pid}\n", log)  # that pid only: not the Helper, not another user's
        self.assertIn("device service answering again", log)

    def test_a_held_claim_skips_the_restart_and_the_report_never_says_none(self):
        self.devicectl(self.HUNG)
        self.assertEqual(self.run_(BIN / "mac-device", "take", self.UDID, "--owner", "ui test", "--minutes", "30").returncode, 0)
        r = self.health()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNone(self.helper.poll(), "nothing killed while a phone is claimed")
        self.assertIn("device service not answering since", r.stdout)
        self.assertIn("not restarted: a phone claim is held", r.stdout)
        self.assertNotIn("None physical", r.stdout)
        self.assertIn("restart skipped", self.log.read_text())
        # --status says so too, above the phones.
        status = self.run_(BIN / "mac-device", "--status").stdout
        self.assertTrue(status.startswith("device service not answering since"), status)

    def test_a_take_during_the_process_lookup_waits_for_the_kill_decision(self):
        # Codex on #1370: the claim check and the kill hold the claims' lock together. The fake ps starts a take of
        # the phone and waits 1 s: the take must block on the lock until health has decided, so it cannot land
        # between the check and the kill.
        self.devicectl(self.HUNG, self.phone())
        marker = self.temp / "took"
        take = (f"{BIN / 'mac-device'} take {self.UDID} --owner racer --minutes 30 > /dev/null 2>&1; "
                f"date +%s.%N > {marker}")
        ps = self.temp / "ps2"
        ps.write_text(f"#!/bin/sh\n( {take} ) </dev/null >/dev/null 2>&1 &\nsleep 1\ndate +%s.%N > {self.temp / 'killed-after'}\n"
                      f"echo '{self.helper.pid} {os.getuid()} /System/Library/CoreDevice/CoreDeviceService'\n")
        ps.chmod(0o755)
        r = self.health(MAC_DEVICE_PS=str(ps))
        self.assertEqual(r.returncode, 0, r.stderr)
        for _ in range(100):
            if marker.exists() and marker.read_text().strip():
                break
            time.sleep(0.1)
        self.assertIsNotNone(self.helper.wait(timeout=5))
        self.assertGreater(float(marker.read_text()), float((self.temp / "killed-after").read_text()),
                           "the take completed only after the lookup and kill had finished")

    def test_a_status_stuck_in_its_listing_does_not_block_the_restart(self):
        # Codex on #1370: --status lists the devices under the claims' lock. With the service hung that listing must be
        # bounded, and health must not wait on the lock before its own listing.
        slow = self.temp / "slow"
        slow.write_text("#!/bin/sh\nsleep 30\n")
        slow.chmod(0o755)
        status = subprocess.Popen([str(BIN / "mac-device"), "--status"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  env=dict(self.env, MAC_DEVICE_LIST=str(slow), MAC_DEVICE_HEALTH_TIMEOUT="3"))
        self.addCleanup(lambda: (status.kill(), status.wait()))
        time.sleep(0.5)
        self.devicectl(self.HUNG, self.phone())
        start = time.monotonic()
        r = self.health(MAC_DEVICE_HEALTH_TIMEOUT="3")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(time.monotonic() - start, 10)
        self.assertIsNotNone(self.helper.wait(timeout=5), "restarted once the bounded status listing gave up")
        self.assertIn("device service was hung and was restarted at", r.stdout)
        self.assertEqual(status.wait(timeout=10), 0, "--status itself gives up after its limit")

    def test_still_hung_after_the_restart_says_so(self):
        self.devicectl(self.HUNG)
        r = self.health()
        self.assertIn("still not answering", r.stdout)
        self.assertIn("the phone list is unknown, not empty", r.stdout)
        self.assertNotIn("None physical", r.stdout)

    def test_a_listing_that_never_answers_counts_as_hung(self):
        fake = self.temp / "slow"
        fake.write_text("#!/bin/sh\nsleep 30\n")
        fake.chmod(0o755)
        self.env["MAC_DEVICE_LIST"] = str(fake)
        start = time.monotonic()
        r = self.health(MAC_DEVICE_HEALTH_TIMEOUT="1", MAC_DEVICE_PS="true")
        self.assertLess(time.monotonic() - start, 10)
        self.assertIn("device service not answering since", r.stdout)
        self.assertIn("no CoreDeviceService process of this user to restart", r.stdout)

    def test_a_phone_unavailable_for_hours_needs_a_person(self):
        self.devicectl(self.phone("unavailable"))
        self.assertNotIn("needs a person", self.health(now=1000000).stdout)
        self.assertNotIn("needs a person", self.health(now=1000000 + 3600).stdout)  # since is kept from the first
        r = self.health(now=1000000 + 3 * 3600)
        self.assertIn(f"example-phone ({self.UDID}): unavailable since", r.stdout)
        self.assertIn("needs a person", r.stdout)
        self.assertIsNone(self.helper.poll(), "an unavailable phone is not a hung service")
        # Back: the flag clears.
        self.devicectl(self.phone())
        self.calls.unlink()
        self.assertNotIn("needs a person", self.health(now=1000000 + 4 * 3600).stdout)

    def test_nothing_attached_is_none(self):
        self.devicectl(self.LIST)
        r = self.health()
        self.assertEqual(r.stdout, "- None physical right now.\n")

    def xcode(self, first, licence=0):
        """A stand-in xcodebuild: its exit status for -checkFirstLaunchStatus and for -license check."""
        fake = self.temp / "xcodebuild"
        fake.write_text(f'#!/bin/sh\n[ "$1" = -license ] && exit {licence}\nexit {first}\n')
        fake.chmod(0o755)
        self.env["MAC_DEVICE_XCODEBUILD"] = str(fake)

    def test_missing_xcode_components_are_named_and_nothing_is_restarted(self):
        # ejc3/aws#1414: after an update devicectl waits for an administrator, which reads as a hang; a restart every hour
        # for a week could not fix it. The listing here would hang the same way: it must not even be asked.
        self.devicectl(self.HUNG)
        self.xcode(first=69)
        state = self.temp / "setup-state"
        state.write_text("state=waiting\ndetail=to install Xcode's components: a build is running\nsince=1\n")
        self.env["MAC_XCODE_SETUP_STATE"] = str(state)
        r = self.health()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Xcode's components are not installed", r.stdout)
        self.assertIn("com.ejc3.xcode-setup installs them by itself", r.stdout)
        self.assertNotIn("sudo", r.stdout, "nobody is sent to run the login user's bundle as root")
        self.assertIn("last said: waiting: to install Xcode's components: a build is running", r.stdout)
        self.assertIn("the phone list is unknown, not empty", r.stdout)
        self.assertIn("the device service was not restarted", r.stdout)
        self.assertNotIn("None physical", r.stdout)
        self.assertNotIn("not answering", r.stdout)
        self.assertIsNone(self.helper.poll(), "CoreDeviceService was left alone")
        self.assertFalse(self.calls.exists(), "devicectl was not run, so it asked nobody for a password")
        self.health(now=1000000 + 3600)
        self.assertEqual(len(self.log.read_text().splitlines()), 1, "logged once, not every hour")
        status = self.run_(BIN / "mac-device", "--status")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("Xcode's components are not installed", status.stdout)
        take = self.run_(BIN / "mac-device", "take", self.UDID, "--owner", "x", "--minutes", "240")
        self.assertEqual(take.returncode, 1, "an unusable phone is not claimed, which would hold the install off")
        self.assertIn("not claimed: Xcode's components are not installed", take.stderr)
        self.assertFalse((self.devices / self.UDID).exists())
        # Without the daemon, a person has to.
        report = self.health(MAC_XCODE_SETUP_STATE="/nonexistent").stdout
        self.assertIn("local administrator", report)
        self.assertNotIn("sudo", report)
        # Installed: back to the list, with no trace of it.
        self.xcode(first=0)
        self.devicectl(self.phone())
        r = self.health(now=1000000 + 7200)
        self.assertIn("example-phone", r.stdout)
        self.assertNotIn("components", r.stdout)

    def test_a_take_asks_xcode_and_lists_the_phones_once(self):
        # Two answers in one take could disagree, and a hang would hold the claims' lock twice as long.
        self.devicectl(self.phone())
        self.assertEqual(self.run_(BIN / "mac-device", "take", "example", "--owner", "x", "--minutes", "5").returncode, 0)
        self.assertEqual(self.calls.read_text(), "x\n")

    def test_a_licence_to_accept_is_the_owners(self):
        self.devicectl(self.HUNG)
        self.xcode(first=69, licence=69)
        r = self.health()
        self.assertIn("local administrator", r.stdout)
        self.assertNotIn("sudo", r.stdout)
        self.assertNotIn("-runFirstLaunch", r.stdout)
        self.assertIsNone(self.helper.poll())

    def test_a_licence_check_that_fails_recommends_no_install(self):
        self.devicectl(self.HUNG)
        self.xcode(first=69, licence=1)
        r = self.health()
        self.assertIn("did not say whether its licence is accepted", r.stdout)
        self.assertNotIn("-runFirstLaunch", r.stdout)

    def test_a_plain_failure_after_the_restart_is_not_a_recovery(self):
        fake = self.temp / "hung-then-broken"
        fake.write_text(f"#!/bin/sh\n[ -e {self.calls} ] && {{ echo 'error: something else'; exit 1; }}\n"
                        f"touch {self.calls}\necho '{self.HUNG}'\nexit 1\n")
        fake.chmod(0o755)
        self.env["MAC_DEVICE_LIST"] = str(fake)
        r = self.health()
        self.assertIn("devicectl failed (exit 1): error: something else", r.stdout)
        self.assertNotIn("None physical", r.stdout)
        self.assertNotIn("answering again", self.log.read_text())

    def test_a_listing_that_closes_its_output_but_never_ends_is_ended(self):
        fake = self.temp / "silent"
        fake.write_text("#!/bin/sh\nexec sleep 600 >/dev/null 2>&1\n")
        fake.chmod(0o755)
        self.env["MAC_DEVICE_LIST"] = str(fake)
        self.assertIn("not answering", self.health(MAC_DEVICE_HEALTH_TIMEOUT="1", MAC_DEVICE_PS="true").stdout)

    def test_a_real_hang_is_still_a_hang_when_xcode_is_ready_or_cannot_say(self):
        for first in (0, 1):
            with self.subTest(first=first):
                self.xcode(first=first)
                self.devicectl(self.HUNG)
                self.assertIn("device service not answering since", self.health(MAC_DEVICE_PS="true").stdout)

    def toolchain_without_devicectl(self):
        fake = self.temp / "no-devicectl"
        fake.write_text("#!/bin/sh\necho 'xcrun: error: unable to find utility \"devicectl\", not a developer tool or in PATH' >&2\nexit 72\n")
        fake.chmod(0o755)
        self.env["MAC_DEVICE_LIST"] = str(fake)

    def test_a_toolchain_without_devicectl_says_so(self):
        self.toolchain_without_devicectl()
        for r in (self.run_(BIN / "mac-device", "--status"), self.health()):
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("devicectl is not available", r.stdout)
            self.assertIn("the phone list is unknown, not empty", r.stdout)
            self.assertNotIn("None physical", r.stdout)
        self.assertIsNone(self.helper.poll())
        take = self.run_(BIN / "mac-device", "take", "example", "--owner", "x", "--minutes", "5")
        self.assertEqual(take.returncode, 2)
        self.assertIn("devicectl is not available", take.stderr)

    def test_the_hosts_xcode_is_used_unless_the_caller_chose_a_toolchain(self):
        # Over SSH the mini's default is the Command Line Tools, which have no devicectl.
        fake = self.temp / "devicectl-by-toolchain"
        fake.write_text(f"#!/bin/sh\necho \"$DEVELOPER_DIR\" >> {self.calls}\necho '{self.phone().splitlines()[1]}'\n")
        fake.chmod(0o755)
        self.env["MAC_DEVICE_LIST"] = str(fake)
        self.env.pop("DEVELOPER_DIR", None)
        host = self.temp / "Applications/Xcode.app/Contents/Developer"
        self.run_(BIN / "mac-device", "--status")
        host.mkdir(parents=True)
        self.assertIn(f"{self.UDID} (example-phone): free", self.run_(BIN / "mac-device", "--status").stdout)
        self.run_(BIN / "mac-device", "--status", env=dict(self.env, DEVELOPER_DIR="/chosen"))
        self.assertEqual(self.calls.read_text().splitlines(), ["", str(host), "/chosen"])


class AgentsMd(Base):
    """The mini's ~/AGENTS.md: the template, then what is on the machine (devices, signing keychains)."""

    def setUp(self):
        super().setUp()
        self.template = self.temp / "mini-AGENTS.md"
        self.template.write_text("# This Mac mini\n\nRules from the template.\n")
        self.out = self.temp / "AGENTS.md"
        fake = self.temp / "devicectl"
        fake.write_text("#!/bin/sh\n"
                        "echo 'Name   Identifier   State   Model   Reality'\n"
                        "echo 'A phone   ID-1 (UDID)   connected   iPhone (iPhone15,3)   physical'\n"
                        "echo 'A sim   ID-2 (UDID)   shutdown   iPhone 17   simulated'\n")
        fake.chmod(0o755)
        self.env.update(MAC_AGENTS_TEMPLATE=str(self.template), MAC_AGENTS_OUT=str(self.out),
                        MAC_AGENTS_DEVICECTL=str(fake), MAC_AGENTS_HOST="mini")

    def write(self):
        return self.run_("zsh", BIN / "mac-agents-md")

    def test_keeps_the_template_and_lists_physical_devices_and_signing_keychains(self):
        kc = self.temp / "agent-work" / "signing"
        kc.mkdir(parents=True)
        (kc / "dev.keychain-db").write_text("")
        (kc / "dev.keychain.pw").write_text("")
        (kc / "lone.keychain-db").write_text("")  # no password file: not usable, not listed
        r = self.write()
        self.assertEqual(r.returncode, 0, r.stderr)
        text = self.out.read_text()
        self.assertTrue(text.startswith("# This Mac mini\n\nRules from the template.\n"))
        self.assertIn("A phone", text)
        self.assertNotIn("A sim", text)
        self.assertIn("~/agent-work/signing/dev.keychain-db", text)
        self.assertNotIn("lone.keychain-db", text)
        self.assertIn("Not installed", text)  # no ~/agent-tools/env.zsh in this home
        self.assertEqual(os.readlink(self.temp / "CLAUDE.md"), str(self.out))

    def test_a_hung_device_service_is_not_reported_as_no_phone(self):
        fake = self.temp / "hung"
        fake.write_text("#!/bin/sh\necho 'ERROR: Timed out waiting for CoreDeviceService to fully initialize.' >&2\nexit 1\n")
        fake.chmod(0o755)
        self.env.update(MAC_AGENTS_DEVICECTL=str(fake), MAC_DEVICE_PS="true", MAC_DEVICE_HEALTH_SETTLE="0")
        self.assertEqual(self.write().returncode, 0)
        text = self.out.read_text()
        self.assertIn("device service not answering since", text)
        self.assertNotIn("None physical", text)

    def test_says_so_when_nothing_is_attached_or_signable(self):
        fake = self.temp / "none"
        fake.write_text("#!/bin/sh\necho 'Name   Identifier   State'\n")
        fake.chmod(0o755)
        self.env["MAC_AGENTS_DEVICECTL"] = str(fake)
        self.assertEqual(self.write().returncode, 0)
        text = self.out.read_text()
        self.assertIn("None physical right now.", text)
        self.assertIn("None: device builds cannot be signed here yet.", text)

    def test_installed_antigravity_guidance_reaches_agent_instructions_without_rule_frontmatter(self):
        rule = self.temp / ".gemini/config/rules/ejc3-antigravity-models.md"
        rule.parent.mkdir(parents=True)
        guide = (ROOT / "scripts/antigravity-models.md").read_text()
        rule.write_text("---\ntrigger: always_on\n---\n" + guide)
        self.assertEqual(self.write().returncode, 0)
        self.assertIn(guide, self.out.read_text())
        self.assertNotIn("trigger: always_on", self.out.read_text())

    def test_on_a_desktop_mac_lists_the_devices_and_no_mini_sections(self):
        self.env["MAC_AGENTS_HOST"] = "mac"
        kc = self.temp / "agent-work" / "signing"
        kc.mkdir(parents=True)
        (kc / "dev.keychain-db").write_text("")
        (kc / "dev.keychain.pw").write_text("")
        self.assertEqual(self.write().returncode, 0)
        text = self.out.read_text()
        self.assertIn("A phone", text)
        self.assertNotIn("iOS toolchain", text)
        self.assertNotIn("signing keychains", text)

    def test_a_members_mac_says_whether_it_is_on_the_pool(self):
        self.env["MAC_AGENTS_HOST"] = "member"
        bindir = self.temp / "fakebin"
        bindir.mkdir()
        launchctl = bindir / "launchctl"
        launchctl.write_text("#!/bin/sh\nexit \"${LAUNCHCTL_RC:-1}\"\n")
        launchctl.chmod(0o755)
        self.env["PATH"] = f"{bindir}:{self.env['PATH']}"
        self.assertEqual(self.write().returncode, 0)
        self.assertIn("Not on the pool", self.out.read_text())
        (self.temp / ".claude").mkdir()
        (self.temp / ".claude" / "settings.json").write_text('{"env": {"HTTPS_PROXY": "http://127.0.0.1:8445"}}')
        self.assertEqual(self.write().returncode, 0)
        self.assertIn("Not on the pool", self.out.read_text(), "settings without a loaded agent is not the pool")
        (self.temp / ".claude" / "settings.json").write_text("{}")
        self.env["LAUNCHCTL_RC"] = "0"
        self.assertEqual(self.write().returncode, 0)
        self.assertIn("Not on the pool", self.out.read_text(), "a loaded agent without the settings is not the pool")
        (self.temp / ".claude" / "settings.json").write_text('{"env": {"HTTPS_PROXY": "http://127.0.0.1:8445"}}')
        self.assertEqual(self.write().returncode, 0)
        text = self.out.read_text()
        self.assertIn("## Found: Claude and the shared pool", text)
        self.assertIn("On the pool:", text)
        self.env["MAC_AGENTS_HOST"] = "mini"
        self.write()
        self.assertNotIn("shared pool", self.out.read_text(), "only a member's Mac gets the pool line")

    def test_refuses_without_its_template_and_leaves_no_file(self):
        self.env["MAC_AGENTS_TEMPLATE"] = str(self.temp / "missing.md")
        r = self.write()
        self.assertEqual(r.returncode, 1)
        self.assertFalse(self.out.exists())

    def test_leaves_a_claude_md_that_is_not_its_link(self):
        own = self.temp / "CLAUDE.md"
        own.write_text("mine\n")
        self.assertEqual(self.write().returncode, 0)
        self.assertEqual(own.read_text(), "mine\n")


class IosToolchain(unittest.TestCase):
    """The mini's host toolchain: every download pinned to a SHA-256, and a mismatch refused."""

    script = (ROOT / "scripts" / "mac" / "ios-toolchain.zsh").read_text()

    def test_pins_each_download(self):
        for name in ("node", "xcodegen", "micromamba", "rustup"):
            m = re.search(r"^%s_sha256=([0-9a-f]+)$" % name, self.script, re.M)
            self.assertIsNotNone(m, name)
            self.assertEqual(len(m.group(1)), 64, name)
        for name in ("node_version", "pnpm_version", "xcodegen_version", "micromamba_version", "cocoapods_version",
                     "rustup_version"):
            self.assertRegex(self.script, r"(?m)^%s=[0-9][0-9.\-]*$" % name)
        self.assertEqual(self.script.count('fetch "https://'), 4)
        # #1175: 2.48.0 broke pod install ("no parent for object Local.xcconfig"); 2.46.0, the MacBook's, works.
        self.assertRegex(self.script, r"(?m)^xcodegen_version=2\.46\.0$")

    def test_installs_ffmpeg_and_rustup_inside_agent_tools(self):
        self.assertRegex(self.script, r"(?m)^ffmpeg_spec='ffmpeg>=7,<8'$")
        self.assertIn('create -y -q -p "$root/ffmpeg" -c conda-forge "$ffmpeg_spec"', self.script)
        self.assertIn('export CARGO_HOME="$root/cargo" RUSTUP_HOME="$root/rustup"', self.script)
        self.assertIn('--default-toolchain none --no-modify-path', self.script)
        self.assertIn('$root/ffmpeg/bin:$root/cargo/bin:', self.script)

    def test_installs_tmux_from_conda_forge_and_links_it_onto_path(self):
        self.assertRegex(self.script, r"(?m)^tmux_spec='tmux>=3\.5,<4'$")
        self.assertIn('create -y -q -p "$root/tmux" -c conda-forge "$tmux_spec"', self.script)
        install = (ROOT / "scripts" / "mac" / "install.zsh").read_text()
        self.assertIn('ln -sfn "$HOME/agent-tools/tmux/bin/tmux" "$bin/tmux"', install)
        self.assertLess(install.index('/bin/zsh "$src/ios-toolchain.zsh"'), install.index('"$bin/tmux"'))

    def test_refuses_a_download_whose_hash_is_not_the_pinned_one(self):
        fetch = re.search(r"(?ms)^fetch\(\) \{.*?^\}", self.script).group(0)
        self.assertIn('[ "$got" = "$3" ] || {', fetch)
        self.assertIn("exit 1", fetch)

    def test_the_mini_setup_ships_and_runs_it(self):
        setup = (ROOT / "scripts" / "mac-setup.sh").read_text()
        self.assertIn("files+=(ios-toolchain.zsh mini-AGENTS.md bin/mac-agents-md xcode-setup)", setup)
        install = (ROOT / "scripts" / "mac" / "install.zsh").read_text()
        build_only = install.split("if [[ $mode = --build-only ]]; then", 1)[1].split("\nelse\n", 1)[0]
        self.assertIn('print -r -- ci > "$HOME/.config/mac-setup/ci-vm"', build_only)
        self.assertIn('/bin/zsh "$src/ios-toolchain.zsh"', install)
        self.assertIn('"$bin/mac-agents-md"', install)
        self.assertIn('agents_md mini "$src/mini-AGENTS.md"', install)
        self.assertIn('agents_md mac "$src/mac-AGENTS.md"', install)
        self.assertIn('agents_md member "$src/member-mac-AGENTS.md"', install)

    def test_a_family_members_mac_is_not_told_it_is_the_owners(self):
        member = (ROOT / "scripts" / "mac" / "member-mac-AGENTS.md").read_text()
        self.assertNotIn("owner's own desktop Mac", member)
        for needle in ("environment **Local**", "/login", "--foreground", "peekaboo see --no-elements"):
            self.assertIn(needle, member)

class RunnerHostAwakeTests(unittest.TestCase):
    """#1284: the Macs that host a CI runner's VM (the mini, the Air) hold a no-sleep assertion; the others do not."""
    INSTALL = (Path(__file__).parent / "mac" / "install.zsh").read_text()

    def test_the_agent_keeps_caffeinate_running(self):
        body = self.INSTALL.split("runner_host_awake() {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("<string>/usr/bin/caffeinate</string><string>-s</string>", body)
        self.assertIn("<key>KeepAlive</key><true/>", body)
        self.assertIn("<key>RunAtLoad</key><true/>", body)
        self.assertIn("sudo pmset -c sleep 0 standby 0 powernap 0 disksleep 0", body)
        self.assertNotIn("sudo -n", body)
        # A changed plist is reloaded: launchd keeps the definition it loaded.
        self.assertIn('if ! cmp -s "$agent.new" "$agent"; then', body)
        self.assertIn('launchctl bootout "gui/$(id -u)/$label"', body)
        self.assertIn('while launchctl print "gui/$(id -u)/$label"', body)

    def test_only_the_runner_hosts_call_it(self):
        mini = self.INSTALL.split("if [[ $mode = --build-only ]]; then\n  # The iOS app toolchain", 1)[1].split("exit 0", 1)[0]
        self.assertIn("runner_host_awake", mini)
        air = self.INSTALL.split('elif [ -f "$src/air-AGENTS.md" ]; then', 1)[1].split("else", 1)[0]
        self.assertIn("runner_host_awake", air)
        member = self.INSTALL.split('if [ -f "$src/member-mac-AGENTS.md" ]; then', 1)[1].split("elif", 1)[0]
        self.assertNotIn("runner_host_awake", member)
        self.assertEqual(self.INSTALL.count("\n  runner_host_awake\n"), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
