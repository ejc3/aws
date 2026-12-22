#!/usr/bin/env python3
"""scripts/mac/xcode-setup (ejc3/aws#1414), the root daemon that finishes Xcode's setup after an update, run on any POSIX
box against a made-up Mac: a folder tree with a stand-in Xcode, codesign, cp -c and launchctl. Each refusal is watched
refusing: the stand-in xcodebuild logs every call with the path it was run from, so "never run as root" is what the
log says, not what the code intends."""

from pathlib import Path
import base64
import fcntl
import gzip
import hashlib
import os
import plistlib
import pty
import pwd
import re
import shutil
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "scripts" / "mac" / "xcode-setup"
BIN = ROOT / "scripts" / "mac" / "bin"
ME = pwd.getpwuid(os.getuid()).pw_name
GUARD = 120  # seconds: a hang guard, never a timing assumption
COMMIT = "0123456789abcdef0123456789abcdef01234567"

# Answers from $T/answers/<question>; one named <question>.copy answers for the root-only copy alone.
XCODEBUILD = r"""#!/bin/sh
T='@T@'
case "$0" in "$T/Library/"*) where=copy ;; *) where=user ;; esac
echo "$where $*" >> "$T/calls"
case "$1" in
  -license) q=licence ;;
  -checkFirstLaunchStatus) q=first ;;
  -runFirstLaunch)
    # What a build or a take would meet now.
    for l in "$T/home/.local/state/mac-build/admission.lock" "$T/home/agent-work/devices/.lock"; do
      flock -n -s "$l" true && echo "free $l" >> "$T/calls"
    done
    echo "an installer line"
    [ -e "$T/answers/install" ] && exit "$(cat "$T/answers/install")"
    echo 0 > "$T/answers/first"; exit 0 ;;
esac
f="$T/answers/$q"; [ $where = copy ] && [ -e "$f.copy" ] && f="$f.copy"
a=$(cat "$f"); [ "$a" = hang ] && exec sleep 600
exit "$a"
"""

# "Signed" is a signer, an identifier and the hash of the one tool; what the real one checks was run by hand on the Mac.
CODESIGN = r"""#!/bin/sh
for app; do :; done
echo "$*" >> '@T@/codesign.args'
s="$app/Contents/_CodeSignature/CodeResources"
case "$*" in *" -R "*) ;; *) [ -d "$app" ]; exit ;; esac  # a plain check: TextEdit's own signature is sound
[ -e "$s" ] || { echo "$app: code object is not signed at all" >&2; exit 1; }
want="apple com.apple.dt.Xcode $(sha256sum < "$app/Contents/Developer/usr/bin/xcodebuild")"
[ "$(cat "$s")" = "$want" ] || { echo "test-requirement: code failed to satisfy specified code requirement(s)" >&2; exit 3; }
"""

LAUNCHCTL = r"""#!/bin/sh
T='@T@'; plist="$T/Library/LaunchDaemons/com.ejc3.xcode-setup.plist"
echo "$*" >> "$T/launchctl.args"
case "$1" in
  print) [ -e "$T/loaded" ] || exit 113; cat "$T/loaded" ;;
  bootstrap) [ ! -e "$T/loaded" ] || exit 5; cat "$3" > "$T/loaded" ;;
  bootout) rm "$T/loaded" ;;
  kickstart) exec python3 -c 'import os, plistlib, sys
a = plistlib.load(open(sys.argv[1], "rb"))["ProgramArguments"]
os.execv(a[0], a)' "$plist" ;;
esac
"""


@unittest.skipIf(os.getuid() == 0, "the test seam is refused for root")
class MadeUpMac(unittest.TestCase):
    def setUp(self):
        self.t = Path(tempfile.mkdtemp(prefix="xcode-setup-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.t, True)
        os.umask(0o022)
        self.dir = self.t / "Library" / "com.ejc3.xcode-setup"
        self.home = self.t / "home"
        self.app = self.home / "Applications" / "Xcode.app"
        self.answers = self.t / "answers"
        for d in ("Library/LaunchDaemons", "bin", "usr/bin", "answers", "System/Applications/TextEdit.app",
                  "home/.local/state/mac-build", "home/agent-work/devices"):
            (self.t / d).mkdir(parents=True)
        self.dir.mkdir()
        # cp's stand-in keeps owners and modes, as root's clones do, and can swap the bundle the moment the copy is made.
        self.script("bin/cp", '#!/bin/sh\n[ "$1" = -c ] || exit 64\nshift\n/bin/cp -p "$@" || exit\n'
                              "[ -x '@T@/swap-after-copy' ] && '@T@/swap-after-copy'\nexit 0\n")
        self.script("bin/rm", '#!/bin/sh\nexec /bin/rm "$@"\n')
        self.script("usr/bin/find", f'#!/bin/sh\nexec {shutil.which("find")} "$@"\n')
        self.script("usr/bin/codesign", CODESIGN)
        self.script("bin/launchctl", LAUNCHCTL)
        self.make_xcode()
        self.answer(licence=0, first=69)
        self.env = dict(os.environ, XCODE_SETUP_TEST_ROOT=str(self.t), XCODE_SETUP_TEST_WAIT="0", XCODE_SETUP_TEST_POLL="1",
                        SUDO_USER=ME, HOME=str(self.home))
        for k in ("MAC_BUILD_SLOT", "MAC_STATE_DIR", "MAC_DEVICE_DIR"):
            self.env.pop(k, None)

    def script(self, name, text):
        p = self.t / name
        p.write_text(text.replace("@T@", str(self.t)))
        p.chmod(0o755)
        return p

    def make_xcode(self, app=None, signer="apple com.apple.dt.Xcode", tool=XCODEBUILD):
        app = app or self.app
        shutil.rmtree(app, True)
        exe = app / "Contents/Developer/usr/bin/xcodebuild"
        exe.parent.mkdir(parents=True)
        exe.write_text(tool.replace("@T@", str(self.t)))
        exe.chmod(0o755)
        (app / "Contents/version.plist").write_bytes(plistlib.dumps({"CFBundleShortVersionString": "99.1"}))
        (app / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.apple.dt.Xcode"}))
        if signer:
            (app / "Contents/_CodeSignature").mkdir()
            digest = hashlib.sha256(exe.read_bytes()).hexdigest()
            (app / "Contents/_CodeSignature/CodeResources").write_text(f"{signer} {digest}  -\n")
        return exe

    def answer(self, **answers):
        for question, value in answers.items():
            (self.answers / question.replace("_", ".")).write_text(str(value))

    def calls(self):
        p = self.t / "calls"
        return p.read_text().splitlines() if p.exists() else []

    def state(self):
        p = self.dir / "state"
        return dict(line.split("=", 1) for line in p.read_text().splitlines()) if p.exists() else {}

    def log(self):
        return (self.dir / "log").read_text()

    def tool(self, *args, **env):
        return subprocess.run([str(TOOL), *args], capture_output=True, text=True, timeout=GUARD, env=dict(self.env, **env))

    def daemon(self, **env):
        r = self.tool("run", "--user", ME, "--xcode", str(self.app), **env)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertEqual(list(self.dir.glob("copy*")), [], "no copy is left behind")
        return self.state()

    def await_state(self, wanted, process):
        deadline = time.monotonic() + GUARD
        while self.state().get("state") != wanted:
            self.assertIsNone(process.poll(), f"the daemon ended before it was {wanted}: {self.state()}")
            self.assertLess(time.monotonic(), deadline, f"hang guard: the daemon never was {wanted}: {self.state()}")
            time.sleep(0.05)

    def assert_nothing_ran_as_root(self):
        self.assertEqual([c for c in self.calls() if c.startswith("copy")], [])
        self.assertNotIn("-runFirstLaunch", " ".join(self.calls()))


class Decision(MadeUpMac):
    def test_with_nothing_to_do_it_only_asks_as_the_login_user_and_is_quiet(self):
        self.answer(first=0)
        self.assertEqual(self.daemon()["state"], "ready")
        self.assertEqual(self.calls(), ["user -license check", "user -checkFirstLaunchStatus"])
        self.assertFalse((self.t / "codesign.args").exists(), "nothing was copied or verified")
        log = self.log()
        self.daemon()
        self.assertEqual(self.log(), log, "a second run with nothing to do logs nothing")

    def test_missing_components_are_installed_from_the_verified_copy(self):
        s = self.daemon()
        self.assertEqual((s["state"], s["detail"]), ("ready", "installed Xcode 99.1's components"))
        self.assertEqual(self.calls(), [
            "user -license check", "user -checkFirstLaunchStatus",
            "copy -license check", "copy -checkFirstLaunchStatus", "copy -runFirstLaunch",
            "copy -license check", "copy -checkFirstLaunchStatus"])
        self.assertIn("installing: Xcode 99.1's components", self.log())
        args = (self.t / "codesign.args").read_text()
        self.assertIn("--verify --deep --strict=all -R =identifier \"com.apple.dt.Xcode\" and (anchor apple or", args)
        self.assertRegex(args.rstrip(), rf"{self.dir}/copy\.[\d.]+/Xcode\.app$", "the copy is what is verified")

    def test_only_xcodes_own_answer_starts_an_install(self):
        # 69 is "not installed"; a crash or an exec failure is not.
        for where, answers in (("user", dict(first=1)), ("copy", dict(first=69, first_copy=127))):
            with self.subTest(where):
                self.answer(**answers)
                self.assertEqual(self.daemon()["state"], "unknown")
                self.assertNotIn("copy -runFirstLaunch", self.calls())

    def test_no_xcode_is_not_an_error(self):
        shutil.rmtree(self.app)
        self.assertEqual(self.daemon()["state"], "absent")

    def test_an_xcodebuild_that_never_answers_is_ended(self):
        self.answer(first="hang")
        s = self.daemon(XCODE_SETUP_TEST_ASK="1")
        self.assertEqual((s["state"], s["detail"]), ("unknown", "xcodebuild -checkFirstLaunchStatus did not answer"))
        self.assert_nothing_ran_as_root()

    def test_a_failed_install_says_why_and_is_not_repeated_every_run(self):
        self.answer(install=70)
        s = self.daemon()
        self.assertEqual(s["state"], "failed")
        self.assertIn("-runFirstLaunch exited 70", s["detail"])
        self.assertIn("an installer line", s["detail"])
        self.daemon()
        self.assertEqual(self.calls().count("copy -runFirstLaunch"), 1)
        f = self.dir / "state"
        # Something else in between does not forget it.
        self.answer(licence=1)
        self.assertEqual(self.daemon()["state"], "unknown")
        self.answer(licence=0)
        self.assertEqual(self.daemon()["state"], "failed")
        self.assertEqual(self.calls().count("copy -runFirstLaunch"), 1)
        f.write_text(re.sub(r"failed_at=\d+", f"failed_at={int(time.time()) - 6 * 3600 - 1}", f.read_text()))
        (self.answers / "install").unlink()
        self.assertEqual(self.daemon()["state"], "ready", "tried again after 6 hours")


class Licence(MadeUpMac):
    def test_a_licence_to_accept_stops_it_and_is_recorded(self):
        self.answer(licence=69)
        s = self.daemon()
        self.assertEqual(s["state"], "licence")
        self.assertIn("the owner's to do", s["detail"])
        self.assertNotIn("sudo", s["detail"], "nobody is sent to run the login user's bundle as root")
        self.assertIn("licence:", self.log())
        self.assert_nothing_ran_as_root()

    def test_the_copys_own_answer_stops_it_too(self):
        # The first answer came from a bundle the login user could have changed.
        self.answer(licence_copy=69)
        self.assertEqual(self.daemon()["state"], "licence")
        self.assertNotIn("copy -runFirstLaunch", self.calls())

    def test_an_unclear_answer_is_not_taken_for_acceptance(self):
        self.answer(licence=1)
        self.assertEqual(self.daemon()["state"], "unknown")
        self.assert_nothing_ran_as_root()


    def test_accepting_one_takes_a_person_at_a_terminal(self):
        r = self.tool("licence")
        self.assertEqual(r.returncode, 1)
        self.assertIn("this needs a terminal", r.stderr)
        self.assert_nothing_ran_as_root()

    def at_a_terminal(self, *args):
        ours, theirs = pty.openpty()
        self.addCleanup(os.close, ours)
        try:
            return subprocess.run([str(TOOL), *args], env=self.env, stdin=theirs, stdout=theirs, stderr=theirs, timeout=GUARD).returncode
        finally:
            os.close(theirs)

    def test_a_person_accepts_it_from_the_verified_copy_only(self):
        self.script("bin/launchctl", "#!/bin/sh\nexit 0\n")
        self.assertEqual(self.at_a_terminal("licence"), 0)
        self.assertEqual(self.calls()[0], "copy -license")
        # Not accepted, or no clear answer: not a success.
        for answer in (69, 1):
            self.answer(licence=answer)
            self.assertEqual(self.at_a_terminal("licence"), 1)
        self.make_xcode(signer=None)
        (self.t / "calls").unlink()
        self.assertEqual(self.at_a_terminal("licence"), 1)
        self.assertEqual(self.calls(), [], "an unsigned one is not run to show its licence")


class Refusal(MadeUpMac):
    def refused(self, why):
        s = self.daemon()
        self.assertEqual(s["state"], "refused", s)
        self.assertIn(why, s["detail"])
        self.assert_nothing_ran_as_root()

    def test_an_unsigned_bundle(self):
        self.make_xcode(signer=None)
        self.refused("not signed at all")

    def test_a_refused_bundle_is_not_copied_again_until_it_changes(self):
        self.make_xcode(signer=None)
        self.refused("not signed at all")
        checks = (self.t / "codesign.args").read_text()
        self.refused("not signed at all")
        self.assertEqual((self.t / "codesign.args").read_text(), checks)
        self.make_xcode()
        self.assertEqual(self.daemon()["state"], "ready")

    def test_a_signature_check_that_does_not_finish_is_not_a_refusal(self):
        self.script("usr/bin/codesign", "#!/bin/sh\nexec sleep 600\n")
        s = self.daemon(XCODE_SETUP_TEST_COPY="2")
        self.assertEqual((s["state"], s["detail"]), ("unknown", "Xcode was not run as root: its signature check did not finish"))
        self.assert_nothing_ran_as_root()

    def test_another_developers_bundle(self):
        self.make_xcode(signer="someone-else com.apple.dt.Xcode")
        self.refused("failed to satisfy specified code requirement")

    def test_apples_signature_on_another_app(self):
        self.make_xcode(signer="apple com.apple.TextEdit")
        self.refused("failed to satisfy specified code requirement")

    def test_a_file_changed_after_signing(self):
        with open(self.app / "Contents/Developer/usr/bin/xcodebuild", "a") as f:
            f.write("# changed\n")
        self.refused("failed to satisfy specified code requirement")

    def test_a_file_somebody_else_may_write(self):
        (self.app / "Contents/version.plist").chmod(0o666)
        self.refused("root does not own every file in it, or others may write to them")
        self.assertFalse((self.t / "codesign.args").exists())

    def test_a_link_in_its_place(self):
        moved = self.app.with_name("Real.app")
        self.app.rename(moved)
        self.app.symlink_to(moved)
        self.refused("it is not a folder")

    def test_a_bundle_swapped_after_the_copy_is_never_run_as_root(self):
        evil = self.t / "evil.app"
        self.make_xcode(evil, tool=f"#!/bin/sh\necho \"evil $0\" >> '{self.t}/evil-ran'\nexit 0\n")
        self.script("swap-after-copy", f"#!/bin/sh\n/bin/mv '{self.app}' '{self.t}/was' && /bin/mv '{evil}' '{self.app}'\n")
        self.assertEqual(self.daemon()["state"], "ready", "the copy made before the swap is the one that ran")
        self.assertIn("copy -runFirstLaunch", self.calls())
        self.assertFalse((self.t / "evil-ran").exists())


class Busy(MadeUpMac):
    def test_it_waits_for_a_build_then_installs_and_holds_new_builds_off(self):
        ready, end = self.t / "building", self.t / "end-build"
        os.mkfifo(end)
        build = subprocess.Popen([str(BIN / "mac-build"), "sh", "-c", f"echo x > {ready}; read x < {end}"], env=self.env)
        self.addCleanup(lambda: (build.kill(), build.wait()))
        deadline = time.monotonic() + GUARD
        while not ready.exists():
            self.assertLess(time.monotonic(), deadline, "hang guard: the build never started")
            time.sleep(0.05)
        # Out of time: it gives up, says so, and has not touched the bundle as root.
        s = self.daemon()
        self.assertEqual((s["state"], s["detail"]), ("waiting", "to install Xcode's components: a build is running"))
        self.assert_nothing_ran_as_root()
        # With time: it waits, and installs once the build is over.
        p = subprocess.Popen([str(TOOL), "run", "--user", ME, "--xcode", str(self.app)],
                             env=dict(self.env, XCODE_SETUP_TEST_WAIT=str(GUARD)))
        self.addCleanup(lambda: (p.kill(), p.wait()))
        since = (self.t / "calls").stat().st_mtime_ns
        self.await_state("waiting", p)
        self.assert_nothing_ran_as_root()
        end.write_text("x\n")
        self.assertEqual(build.wait(GUARD), 0)
        self.assertEqual(p.wait(GUARD), 0)
        self.assertEqual(self.state()["state"], "ready")
        self.assertGreater((self.t / "calls").stat().st_mtime_ns, since)
        self.assertEqual([c for c in self.calls() if c.startswith("free")], [], "both locks were held while it installed")

    def test_it_waits_for_a_phone_claim(self):
        phone = ["00008120-000A1B2C3D4E5F60", "--owner", "ui test"]
        env = dict(self.env, MAC_DEVICE_LIST="true")
        device = str(BIN / "mac-device")
        subprocess.run([device, "take", *phone, "--minutes", "30"], env=env, check=True, capture_output=True)
        self.assertEqual(self.daemon()["detail"], "to install Xcode's components: a phone is claimed")
        self.assert_nothing_ran_as_root()
        log = self.log()
        self.daemon()
        self.assertEqual(self.log(), log, "still waiting is not logged again")
        subprocess.run([device, "release", *phone], env=env, check=True, capture_output=True)
        self.assertEqual(self.daemon()["state"], "ready")

    def test_new_work_is_held_off_on_an_account_that_never_built(self):
        shutil.rmtree(self.home / ".local")
        shutil.rmtree(self.home / "agent-work")
        self.assertEqual(self.daemon()["state"], "ready")
        self.assertEqual([c for c in self.calls() if c.startswith("free")], [])

    def test_after_an_hour_of_waiting_new_builds_let_it_go_first(self):
        state = self.dir / "state"
        build = [str(BIN / "mac-build"), "sh", "-c", f"echo x > {self.t}/built"]
        env = dict(self.env, MAC_XCODE_SETUP_STATE=str(state))
        now = int(time.time())
        state.write_text(f"state=waiting\ndetail=x\nsince={now - 4000}\nchecked={now}\n")
        said = self.t / "said"
        with open(said, "w") as err:
            p = subprocess.Popen(build, env=env, stderr=err)
        self.addCleanup(lambda: (p.kill(), p.wait()))
        deadline = time.monotonic() + GUARD
        while "Xcode's components install next" not in said.read_text():
            self.assertLess(time.monotonic(), deadline, "hang guard: the build never said it waits")
            time.sleep(0.05)
        self.assertFalse((self.t / "built").exists())
        self.assertEqual(self.daemon()["state"], "ready", "nothing builds, so it installs")
        self.assertEqual(p.wait(GUARD), 0)
        self.assertTrue((self.t / "built").exists())
        # Never for good: a build gives way for so long, then runs.
        state.write_text(f"state=waiting\ndetail=x\nsince={now - 4000}\nchecked={now}\n")
        r = subprocess.run(build, env=dict(env, MAC_BUILD_GIVE_WAY="1"), capture_output=True, text=True, timeout=GUARD)
        self.assertEqual(r.returncode, 0)
        # Waiting for less than an hour, or a daemon that is gone, holds nothing up.
        for since, checked in ((now - 60, now), (now - 90000, now - 86400)):
            state.write_text(f"state=waiting\ndetail=x\nsince={since}\nchecked={checked}\n")
            self.assertEqual(subprocess.run(build, env=env, capture_output=True, text=True, timeout=GUARD).stderr, "")

    def test_an_expired_claim_does_not_hold_it(self):
        (self.home / "agent-work/devices/x").write_text("owner=gone\nsince=1\nuntil=2\n")
        self.assertEqual(self.daemon()["state"], "ready")


class Install(MadeUpMac):
    def setUp(self):
        super().setUp()
        self.dir.rmdir()
        self.answer(first=0)
        self.plist = self.t / "Library/LaunchDaemons/com.ejc3.xcode-setup.plist"

    def install(self):
        r = self.tool("install", "--commit", COMMIT)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def kickstart(self):
        """launchd's part: the job runs when it is loaded."""
        subprocess.run([str(self.t / "bin/launchctl"), "kickstart"], env=self.env, check=True, timeout=GUARD)

    def test_install_twice_verify_and_uninstall(self):
        before = sorted(p for p in self.t.rglob("*") if self.dir not in p.parents)
        out = self.install()
        self.assertIn(f"installed from commit {COMMIT}", out)
        self.assertIn(f"0755 {ME}:", out)
        script = self.dir / "xcode-setup"
        self.assertEqual(script.read_bytes(), TOOL.read_bytes())
        job = plistlib.loads(self.plist.read_bytes())
        self.assertEqual(job["ProgramArguments"], [str(script), "run", "--user", ME, "--xcode", str(self.app)])
        self.assertEqual(job["WatchPaths"], [f"{self.app}/Contents/version.plist", f"{self.app}/Contents/Info.plist"])
        self.assertTrue(job["RunAtLoad"])
        self.assertEqual(job["StartInterval"], 600)
        self.install()  # over itself: unloaded, replaced, loaded again
        self.kickstart()
        r = self.tool("verify")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for line in ("TEST TREE", f"0644 {ME}:", f"installed from commit {COMMIT}", "now: ready:", "launchd has com.ejc3.xcode-setup loaded", "; nothing to do", "builds and phones: idle",
                     "its files root's: refused:", "TextEdit, soundly signed, is not taken for Xcode",
                     "copied and verified in", "Xcode 99.1 as root, from the verified copy: ready", "the copy was removed",
                     "all checks passed"):
            self.assertIn(line, r.stdout)
        self.assertNotIn("copy -runFirstLaunch", self.calls(), "a check installs nothing")
        self.assertEqual(self.tool("uninstall").returncode, 0)
        shutil.rmtree(self.home / "x", True)
        made_by_the_mac = {self.t / n for n in ("calls", "codesign.args", "launchctl.args")}
        locks = {self.home / ".local/state/mac-build/admission.lock", self.home / "agent-work/devices/.lock"}
        after = sorted(p for p in self.t.rglob("*") if p not in made_by_the_mac | locks)
        self.assertEqual(after, before, "everything it installed is gone, and nothing else")

    def test_verify_changes_nothing_and_fails_without_a_self_test(self):
        self.install()
        r = self.tool("verify", XCODE_SETUP_TEST_VERIFY="1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL  the daemon has not tested itself", r.stdout)
        self.assertEqual(self.calls(), [])

    def test_the_lock_is_roots_alone(self):
        # flock needs only a readable file: anybody who could open it could hold the daemon off for good.
        self.install()
        self.kickstart()
        self.assertEqual((self.dir / "lock").stat().st_mode & 0o777, 0o600)
        (self.dir / "lock").chmod(0o644)
        r = self.tool("verify")
        self.assertEqual(r.returncode, 1)
        self.assertIn("lock: readable by others", r.stdout)

    def test_neither_install_nor_uninstall_interrupts_an_install_of_components(self):
        self.install()
        with open(self.dir / "installing") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for args in (("uninstall",), ("install", "--commit", COMMIT)):
                r = self.tool(*args)
                self.assertEqual(r.returncode, 1)
                self.assertIn("installing Xcode's components now", r.stderr)
            self.assertTrue(self.plist.exists() and (self.t / "loaded").exists())
        self.assertEqual(self.tool("uninstall").returncode, 0)

    def test_verify_fails_on_a_file_others_may_write(self):
        self.install()
        self.kickstart()
        (self.dir / "xcode-setup").chmod(0o775)
        r = self.tool("verify")
        self.assertEqual(r.returncode, 1)
        self.assertIn(f"FAIL  {self.dir}/xcode-setup: mode 0775", r.stdout)

    def test_verify_fails_when_an_unsigned_bundle_would_be_accepted(self):
        self.script("usr/bin/codesign", "#!/bin/sh\nexit 0\n")
        self.install()
        self.kickstart()
        r = self.tool("verify")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout.count("FAIL  a made-up unsigned Xcode, its files root's: ACCEPTED"), 2, r.stdout)

    def failing_check(self, text):
        """Installed and self-tested as things are now: verify fails, and says FAIL beside this text."""
        self.install()
        self.kickstart()
        r = self.tool("verify")
        self.assertEqual((r.returncode, r.stderr), (1, ""), r.stdout)
        self.assertRegex(r.stdout, rf"(?m)^FAIL  .*{text}")
        for line in r.stdout.splitlines():
            self.assertNotRegex(line, r"^(ok|FAIL)\s*$", "a check says what it checked")

    def test_the_self_test_fails_when_the_login_users_question_goes_unanswered(self):
        self.answer(licence=126)
        self.failing_check(f"dry run as {ME}: unknown: xcodebuild -license check exited 126")

    def test_the_self_test_fails_when_builds_cannot_be_checked(self):
        (self.home / ".local/state/mac-build/admission.lock").mkdir()
        self.failing_check("builds and phones: .*admission.lock")

    def test_the_self_test_fails_when_another_app_passes_for_xcode(self):
        self.script("usr/bin/codesign", CODESIGN.replace("for app; do :; done", 'for app; do :; done\ncase "$app" in *TextEdit*) exit 0 ;; esac'))
        self.failing_check("Apple's TextEdit, soundly signed, is not taken for Xcode")

    def test_the_self_test_fails_when_there_is_no_other_app_to_refuse(self):
        (self.t / "System/Applications/TextEdit.app").rmdir()
        self.failing_check("Apple's TextEdit, soundly signed, is not taken for Xcode")

    def test_the_self_test_fails_when_the_installed_xcode_is_refused(self):
        self.make_xcode(signer=None)
        self.failing_check("the installed Xcode: refused: .*not signed at all")

    def test_the_self_test_fails_when_the_copy_answers_otherwise(self):
        self.answer(first_copy=69)
        self.failing_check("Xcode 99.1 as root, from the verified copy: needed")

    def test_the_self_test_fails_when_the_copy_stays(self):
        self.script("bin/rm", '#!/bin/sh\ncase "$*" in *copy.*) exit 1 ;; esac\nexec /bin/rm "$@"\n')
        self.install()
        subprocess.run([str(self.t / "bin/launchctl"), "kickstart"], env=self.env, timeout=GUARD)  # it ends in an error too
        self.assertRegex((self.dir / "self-test.result").read_text(), "(?m)^FAIL  the copy was removed$")

    def test_verify_reports_when_cleanup_fails_after_installing_components(self):
        self.install()
        self.kickstart()
        self.answer(first=69)
        self.script("bin/rm", '#!/bin/sh\ncase "$*" in *copy.*) exit 1 ;; esac\nexec /bin/rm "$@"\n')
        run = self.tool("run", "--user", ME, "--xcode", str(self.app))
        self.assertEqual(run.returncode, 1)
        self.assertIn("copy -runFirstLaunch", self.calls())
        result = self.tool("verify")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("could not be removed", result.stdout)

    def test_a_check_without_a_text_is_a_failure(self):
        # The first version on the Mac printed "ok" and nothing else for two checks that had failed.
        self.install()
        self.kickstart()
        result = self.dir / "self-test.result"
        whole = result.read_text()
        for text in (whole.replace("ok    builds and phones: idle", "ok    "), whole.split("\n", 1)[1], ""):
            result.write_text(text)
            r = self.tool("verify")
            self.assertEqual(r.returncode, 1, r.stdout)
            self.assertIn("the self-test is incomplete", r.stdout)
        result.write_text(whole)
        self.assertEqual(self.tool("verify").returncode, 0)

    def test_verify_fails_on_a_daemon_that_gets_nowhere(self):
        self.install()
        self.kickstart()
        state, now = self.dir / "state", int(time.time())
        for text in (f"state=ready\ndetail=x\nchecked={now - 7300}\n", f"state=unknown\ndetail=x\nchecked={now}\n",
                     f"state=installing\ndetail=x\nchecked={now - 5400}\n",
                     f"state=waiting\ndetail=to install: /x/admission.lock: Permission denied\nchecked={now}\n"):
            state.write_text(text)
            r = self.tool("verify")
            self.assertEqual(r.returncode, 1)
            self.assertIn("FAIL  now: ", r.stdout)

    def test_a_folder_others_may_write_is_not_installed_into(self):
        (self.t / "Library").chmod(0o775)
        r = self.tool("install", "--commit", COMMIT)
        self.assertEqual(r.returncode, 1)
        self.assertIn("is not safe to install into: mode 0775", r.stderr)
        self.assertFalse(self.dir.exists() or self.plist.exists())

    def test_the_folder_tree_is_only_a_test_seam(self):
        text = TOOL.read_text()
        self.assertIn("my $T = $> != 0 && ", text)
        self.assertEqual(text.count("XCODE_SETUP_TEST_ROOT"), 1)
        env = {k: v for k, v in self.env.items() if k != "XCODE_SETUP_TEST_ROOT"}
        r = subprocess.run([str(TOOL), "uninstall"], env=env, capture_output=True, text=True, timeout=GUARD)
        self.assertEqual((r.returncode, r.stderr), (1, "xcode-setup: run this as root\n"))


@unittest.skipUnless(os.getuid() == 0, "run as: sudo unshare -m python3 scripts/test-xcode-setup.py RealRoot")
class RealRoot(unittest.TestCase):
    """The same, with real root and a real login user, where the test seam is refused: inside a throwaway overlay of this
    machine's own files, so /Library and the stand-in tools exist only there. What it adds: rights are really dropped,
    and a file the login user owns is really refused."""

    USER = "xcode-setup-tester"

    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="xcode-setup-root-"))
        self.addCleanup(shutil.rmtree, self.d, True)
        self.addCleanup(subprocess.run, ["umount", "-R", "-l", str(self.d)])
        self.mount("-t", "tmpfs", "tmpfs", self.d)
        for n in ("up", "work", "root"):
            (self.d / n).mkdir()
        self.root = self.d / "root"
        self.mount("-t", "overlay", "overlay", "-o", f"lowerdir=/,upperdir={self.d}/up,workdir={self.d}/work", self.root)
        self.mount("--rbind", "/proc", self.root / "proc")
        self.mount("--rbind", "/dev", self.root / "dev")
        self.chroot("useradd", "-m", "-G", "users", self.USER)
        for n in ("Library/LaunchDaemons", "System/Applications/TextEdit.app", "answers", "usr/local/bin"):
            (self.root / n).mkdir(parents=True, exist_ok=True)
        for n, text in (("usr/bin/codesign", CODESIGN), ("bin/launchctl", LAUNCHCTL)):
            self.write(n, text)
        self.write("cp-as-clones", "#!/usr/bin/python3 -I\nimport os, shutil, sys\nsrc, dst = sys.argv[-2:]\n"
                   "shutil.copytree(src, dst, symlinks=True)\nfor d, ds, fs in os.walk(src):\n    for n in ['.'] + ds + fs:\n"
                   "        s = os.lstat(os.path.join(d, n))\n"
                   "        os.lchown(os.path.join(dst, os.path.relpath(os.path.join(d, n), src)), s.st_uid, s.st_gid)\n")
        self.mount("--bind", self.root / "cp-as-clones", self.root / "bin/cp")
        self.write("xcode-setup", TOOL.read_text())
        self.home = self.root / "home" / self.USER
        self.app = self.home / "Applications/Xcode.app"
        self.t = ""  # the stand-ins' paths, as seen inside
        MadeUpMac.make_xcode(self, tool=XCODEBUILD.replace('echo "$where $*"', 'echo "$where uid=$(id -u) groups=$(id -G) $*"'))
        self.chroot("chown", self.USER + ":", f"/home/{self.USER}/Applications")
        self.user = self.chroot("id", "-u", self.USER).strip()
        self.group = self.chroot("id", "-g", self.USER).strip()
        self.write("calls", "", 0o666)
        self.say(licence=0, first=69)

    def mount(self, *args):
        subprocess.run(["mount", *map(str, args)], check=True)

    def write(self, name, text, mode=0o755):
        p = self.root / name
        p.write_text(text.replace("@T@", ""))
        p.chmod(mode)

    def say(self, **answers):
        for k, v in answers.items():
            self.write(f"answers/{k}", str(v), 0o644)

    def chroot(self, *args, check=True, **env):
        r = subprocess.run(["chroot", str(self.root), *args], capture_output=True, text=True, timeout=GUARD,
                           env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", **env})
        if check:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def test_as_root(self):
        # The seam names another folder; root ignores it.
        out = self.chroot("/xcode-setup", "install", "--commit", COMMIT, SUDO_USER=self.USER, XCODE_SETUP_TEST_ROOT="/elsewhere")
        self.assertIn("0755 root:root /Library/com.ejc3.xcode-setup/xcode-setup", out)
        self.chroot("/bin/launchctl", "kickstart")  # as launchd does on loading it: the self-test, then the install
        state = (self.root / "Library/com.ejc3.xcode-setup/state").read_text()
        self.assertIn("state=ready\ndetail=installed Xcode 99.1's components", state)
        calls = (self.root / "calls").read_text().splitlines()
        self.assertIn("copy uid=0 groups=0 -runFirstLaunch", calls)
        asked = [c for c in calls if c.startswith("user")]
        self.assertEqual({c.split(" -")[0] for c in asked}, {f"user uid={self.user} groups={self.group}"},
                         "the user's bundle runs with the login user's uid and one group, never root's")
        self.assertFalse([c for c in calls if c.startswith("copy") and "uid=0 " not in c])
        # As the login user: checking needs no root.
        out = self.chroot("setpriv", "--reuid", self.user, "--regid", self.group, "--clear-groups", "/xcode-setup", "verify")
        self.assertRegex(out, r"ok    a made-up unsigned Xcode, its files root's: refused: it does not carry Apple's signature")
        self.assertRegex(out, rf"ok    a made-up unsigned Xcode, its files partly {self.USER}'s: refused: root does not own every file")
        self.assertIn("all checks passed", out)
        # An Xcode with one file of the login user's, everything else as it should be.
        self.say(first=69)
        self.chroot("chown", self.USER, f"/home/{self.USER}/Applications/Xcode.app/Contents/version.plist")
        (self.root / "calls").write_text("")
        self.chroot("/bin/launchctl", "kickstart")
        self.assertIn("state=refused", (self.root / "Library/com.ejc3.xcode-setup/state").read_text())
        self.assertNotIn("copy", (self.root / "calls").read_text())
        self.chroot("/xcode-setup", "uninstall")
        self.assertEqual(list((self.root / "Library").rglob("*")), [self.root / "Library/LaunchDaemons"])


class Route(unittest.TestCase):
    """scripts/mac-setup.sh mini --xcode-setup: what reaches the mini, and how."""

    def setUp(self):
        self.t = Path(tempfile.mkdtemp(prefix="xcode-setup-route-"))
        self.addCleanup(shutil.rmtree, self.t, True)
        ssh = self.t / "ssh"
        ssh.write_text('#!/bin/sh\nprintf "%s\\0" "$@" > "$OUT/args"\ncat > "$OUT/stdin"\n')
        ssh.chmod(0o755)
        self.env = dict(os.environ, PATH=f"{self.t}{os.pathsep}{os.environ['PATH']}", OUT=str(self.t))

    def setup_(self, *args):
        return subprocess.run([str(ROOT / "scripts/mac-setup.sh"), *args], env=self.env, input="a-password\n", text=True,
                              capture_output=True, timeout=GUARD)

    def test_install_sends_the_commits_own_file_and_leaves_stdin_to_sudo(self):
        head = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        blob = subprocess.run(["git", "-C", str(ROOT), "show", f"{head}:scripts/mac/xcode-setup"], check=True, capture_output=True).stdout
        r = self.setup_("mini", "--xcode-setup", "install", head)
        self.assertEqual(r.returncode, 0, r.stderr)
        remote = (self.t / "args").read_text().split("\0")[-2]
        self.assertTrue(remote.startswith('/usr/bin/sudo -k -S -p "" /bin/sh -c '), remote[:80])
        payload, digest, commit = re.search(r"xcode-setup '([A-Za-z0-9+/=]+)' ([0-9a-f]{64}) ([0-9a-f]{40})$", remote).groups()
        self.assertEqual(gzip.decompress(base64.b64decode(payload)), blob)
        self.assertEqual((digest, commit), (hashlib.sha256(blob).hexdigest(), head))
        self.assertEqual((self.t / "stdin").read_text(), "a-password\n", "stdin is sudo's")
        self.assertNotIn("a-password", remote + r.stdout + r.stderr)
        subprocess.run(["sh", "-n", "-c", remote], check=True)

    def remote(self, *args):
        self.assertEqual(self.setup_("mini", "--xcode-setup", *args).returncode, 0)
        return (self.t / "args").read_text().split("\0")[-2]

    def test_verify_takes_no_password_and_uninstall_does(self):
        self.assertEqual(self.remote("verify"), "/usr/bin/env -i /usr/bin/perl /Library/com.ejc3.xcode-setup/xcode-setup verify")
        self.assertEqual((self.t / "stdin").read_text(), "")
        remote = self.remote("uninstall")
        self.assertTrue(remote.startswith('/usr/bin/sudo -k -S -p "" /bin/sh -c ') and remote.endswith(" xcode-setup uninstall"), remote)
        self.assertEqual((self.t / "stdin").read_text(), "a-password\n")
        subprocess.run(["sh", "-n", "-c", remote], check=True)

    def test_anything_else_is_refused(self):
        for args in (["mac", "--xcode-setup", "verify"], ["mini", "--xcode-setup"], ["mini", "--xcode-setup", "install"],
                     ["mini", "--xcode-setup", "install", "main"], ["mini", "--xcode-setup", "verify", "x"],
                     ["mini", "--xcode-setup", "licence"]):  # no terminal
            self.assertEqual(self.setup_(*args).returncode, 2, args)
        self.assertFalse((self.t / "args").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
