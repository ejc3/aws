#!/usr/bin/env python3
"""mac-tart-upgrade.sh against a fake mini: ssh runs its script here, with a fake Tart, launchd, download and signature."""

import hashlib
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import unittest

SCRIPT = Path(__file__).with_name("mac-tart-upgrade.sh")
NEW = re.search(r"^VERSION=(\S+)", SCRIPT.read_text(), re.M)[1]

# The VM is a `sleep`; launchd starts the next one, with the Tart in place then, when the guest goes down. The guest's
# commands really run, in zsh, with its own HOME and pretend tools.
TART = """#!/bin/bash
v=$(cat "$(dirname "$0")/version")
[ "$1" = --version ] && { echo "$v"; exit; }
[ "$1 $2" = "exec ci" ] && [ ! -e "$FAKE/silent" ] || exit 1
echo "$v $*" >> "$FAKE/calls"
[ "$(cat "$FAKE/runs")" != 2.38.0 ] || echo x >> "$FAKE/sockets"
shift 2
HOME="$FAKE/guest" exec "$@"
"""
START = """#!/bin/bash
sleep 300 >/dev/null 2>&1 </dev/null &
echo $! > "$FAKE/pid"
app="$HOME/Applications/tart.app/Contents/MacOS"
"$app/tart" --version > "$FAKE/runs"
ls -i "$app/tart" | awk '{ print $1 }' > "$FAKE/inode"
: > "$FAKE/sockets"
[ "$(cat "$FAKE/runs")" != "$(cat "$FAKE/broken")" ] || { touch "$FAKE/silent"; exit; }
rm -f "$FAKE/silent"
[ ! -e "$FAKE/late" ] || exit 0
touch "$FAKE/loaded/actions.runner.a.mini-3" "$FAKE/loaded/actions.runner.b.mini-4"
"""
LAUNCHCTL = """#!/bin/bash
name=$(basename "${@: -1}" .plist)
case "$1 $name" in
  "print com.ejcampbell.tart.ci") printf '\\tpid = %s\\n' "$(cat "$FAKE/pid")" ;;
  "kickstart com.ejcampbell.tart.ci") [ ! -e "$FAKE/stays" ] || exit 1; kill "$(cat "$FAKE/pid")"; "$FAKE/start" ;;
  "print "*) [ -e "$FAKE/loaded/$name" ] && printf '\\tstate = running\\n' ;;
  "bootout "*) rm "$FAKE/loaded/$name"; ;;
  "bootstrap "*) [ ! -e "$FAKE/stuck" ] && touch "$FAKE/loaded/$name" ;;
esac
"""
# Each look takes the first line of `ps`, and the last one stays.
PS = """#!/bin/bash
head -n 1 "$FAKE/ps"
[ "$(wc -l < "$FAKE/ps")" -lt 2 ] || sed -i 1d "$FAKE/ps"
"""
TOOLS = {
    "ssh": '#!/bin/bash\nwhile [ "$1" != /bin/bash ]; do shift; done\nexec "$@"\n',
    "launchctl": LAUNCHCTL,
    "ps": PS,
    "sudo": '#!/bin/bash\n[ "$2" = /sbin/shutdown ] && [ ! -e "$FAKE/stays" ] || exit 1\nkill "$(cat "$FAKE/pid")"\nHOME="$FAKE/../home" "$FAKE/start"\n',
    "lockf": '#!/bin/bash\nshift 3\nexec flock -o -n -E 75 "$@"\n',
    "lsof": '#!/bin/bash\ncase "$*" in *txt*) sed s/^/i/ "$FAKE/inode" ;; *) sed "s/.*/unix/" "$FAKE/sockets" ;; esac\n',
    "curl": '#!/bin/bash\nwhile [ "$1" != -o ]; do shift; done\ncp "$FAKE/tart.tar.gz" "$2"\n',
    "shasum": '#!/bin/bash\nsed "s/^[0-9a-f]*/$(cat "$FAKE/sha")/" | sha256sum -c -\n',
    "codesign": '#!/bin/bash\n[ "$1" != -dv ] || echo "TeamIdentifier=$(cat "$FAKE/team")" >&2\n',
}
NO_JOB = "/Users/admin/actions-runner/bin/Runner.Listener run --startuptype service"
JOB = "/Users/admin/actions-runner/bin/Runner.Worker spawnclient 117 120"


class Upgrade(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home, self.fake = Path(temp.name, "home"), Path(temp.name, "fake")
        self.apps = self.home / "Applications"
        agents = self.fake / "guest/Library/LaunchAgents"
        for d in (self.apps, self.home / ".local/bin", self.home / "Library/Logs", self.fake / "bin", self.fake / "loaded", agents):
            d.mkdir(parents=True)
        for name in ("a.mini-3", "b.mini-4"):
            (agents / f"actions.runner.{name}.plist").touch()
        self.app(self.apps / "tart.app", "2.38.0")
        (self.home / ".local/bin/tart").symlink_to(self.apps / "tart.app/Contents/MacOS/tart")
        self.app(self.fake / "tart.app", NEW)
        with tarfile.open(self.fake / "tart.tar.gz", "w:gz") as tar:
            tar.add(self.fake / "tart.app", "tart.app")
        self.say("sha", hashlib.sha256((self.fake / "tart.tar.gz").read_bytes()).hexdigest())
        self.say("team", "9M2P8L4D89")
        self.say("ps", NO_JOB)
        self.say("broken", "none")
        for name, text in TOOLS.items():
            self.tool(self.fake / "bin" / name, text)
        self.tool(self.fake / "start", START)
        self.builds("slot 1: free\nslot 2: free")
        self.env = {**os.environ, "HOME": str(self.home), "FAKE": str(self.fake), "TART_UPGRADE_WAIT": "60",
                    "PATH": f"{self.fake}/bin:{os.environ['PATH']}"}
        self.start()
        self.addCleanup(lambda: subprocess.run(["kill", self.read("pid")], stderr=subprocess.DEVNULL))
        self.pid = self.read("pid")

    def start(self):
        subprocess.run([self.fake / "start"], env=self.env, check=True)

    def tool(self, path, text):
        path.write_text(text)
        path.chmod(0o755)

    def app(self, path, version):
        bin = path / "Contents/MacOS"
        bin.mkdir(parents=True)
        self.tool(bin / "tart", TART)
        (bin / "version").write_text(version)

    def builds(self, status):
        self.tool(self.home / ".local/bin/mac-build", f"#!/bin/bash\necho '{status}'\n")

    def say(self, name, text):
        (self.fake / name).write_text(text + "\n")

    def read(self, name):
        return (self.fake / name).read_text().strip()

    def loaded(self):
        return len(list((self.fake / "loaded").iterdir()))

    def run_it(self, *args, **env):
        return subprocess.run([SCRIPT, "mini", *args], env={**self.env, **env}, text=True, capture_output=True, timeout=120)

    def version(self, app="tart.app"):
        path = self.apps / app / "Contents/MacOS/version"
        return path.read_text() if path.exists() else None

    def assert_untouched(self):
        self.assertEqual((self.version(), self.read("pid"), self.loaded()), ("2.38.0", self.pid, 2))
        self.assertEqual([p.name for p in self.apps.iterdir()], ["tart.app"])

    def assert_ran(self, r, now, before):
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.version(), self.version("tart-previous.app"), self.read("runs")), (now, before, now))
        self.assertEqual(self.loaded(), 2)
        self.assertEqual(sorted(p.name for p in self.apps.iterdir()), ["tart-previous.app", "tart.app"])

    def test_upgrade_restarts_the_vm_on_the_new_tart_and_back_undoes_it(self):
        r = self.run_it()
        self.assert_ran(r, NEW, "2.38.0")
        self.assertNotEqual(self.read("pid"), self.pid)
        self.assertIn("Sockets: 0, and 0 after 10 calls", r.stdout)
        # The guest is told by the Tart its VM runs on.
        down = [c for c in self.read("calls").splitlines() if "shutdown" in c]
        self.assertEqual([c.split()[0] for c in down], ["2.38.0"])
        pid = self.read("pid")
        self.assertIn("already", self.run_it().stdout)
        self.assertEqual(self.read("pid"), pid)
        self.assert_ran(self.run_it("--back"), "2.38.0", NEW)
        pid = self.read("pid")
        self.assertIn("already", self.run_it("--back").stdout)
        self.assertEqual((self.read("pid"), self.version()), (pid, "2.38.0"))

    def test_a_second_back_finishes_the_first_and_never_goes_forward(self):
        self.assertEqual(self.run_it().returncode, 0)
        self.say("late", "")
        r = self.run_it("--back", TART_UPGRADE_WAIT="3")
        self.assertIn("MAY BE DOWN", r.stdout)
        (self.fake / "late").unlink()
        self.assert_ran(self.run_it("--back"), "2.38.0", NEW)

    def test_a_guest_that_will_not_go_down_gets_its_runners_back(self):
        self.say("stays", "")
        r = self.run_it(TART_UPGRADE_WAIT="2")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("its runners take jobs again", r.stdout)
        self.assertEqual((self.read("pid"), self.loaded()), (self.pid, 2))

    def test_nothing_changes_while_a_job_or_a_build_runs_or_the_vm_is_silent(self):
        free = "slot 1: free\nslot 2: free"
        for what, busy, idle in (
            ("a CI job runs", lambda: self.say("ps", JOB), lambda: self.say("ps", NO_JOB)),
            ("a build holds a slot", lambda: self.builds("slot 1: pid 7 since x: swift build\nslot 2: free"), lambda: self.builds(free)),
            ("a build holds a slot", lambda: self.builds("slot 1: free\nslot 2, held for 5 min: pid 7: swift build"), lambda: self.builds(free)),
            ("does not say", lambda: self.say("silent", ""), lambda: (self.fake / "silent").unlink()),
        ):
            for mode in ([], ["--check"]):
                with self.subTest(what=what, mode=mode):
                    busy()
                    r = self.run_it(*mode)
                    self.assertEqual(r.returncode, 75, r.stdout + r.stderr)
                    self.assertIn(what, r.stdout)
                    self.assert_untouched()
                    idle()
        self.assertEqual(self.run_it("--check").returncode, 0)
        self.assert_untouched()

    def test_a_job_taken_after_the_first_look_is_not_ended(self):
        self.say("ps", f"{NO_JOB}\n{JOB}")
        r = self.run_it()
        self.assertEqual(r.returncode, 75, r.stdout + r.stderr)
        self.assert_untouched()
        self.assertNotIn("bootstrap", self.read("calls"))

    def test_a_swap_that_fails_puts_the_runners_back_or_says_they_are_off(self):
        # No mv into place: the new version's rename fails, and the old one goes back.
        self.tool(self.fake / "bin/mv", '#!/bin/bash\ncase "$1" in *tart-new*) exit 1 ;; esac\nexec /bin/mv "$@"\n')
        r = self.run_it()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("its runners take jobs again", r.stdout)
        self.assert_untouched()
        self.say("stuck", "")
        self.tool(self.fake / "bin/sleep", "#!/bin/bash\n")
        r = self.run_it()
        self.assertIn("RUNNERS ARE OFF", r.stdout)
        self.assertEqual((r.returncode, self.version()), (1, "2.38.0"))

    def test_a_second_run_finishes_one_that_stopped_after_the_swap(self):
        (self.apps / "tart.app").rename(self.apps / "tart-previous.app")
        self.app(self.apps / "tart.app", NEW)
        for p in (self.fake / "loaded").iterdir():
            p.unlink()
        r = self.run_it()
        self.assertIn("does not run on that Tart yet", r.stdout)
        self.assert_ran(r, NEW, "2.38.0")

    def test_a_vm_silent_on_the_new_tart_goes_back_only_when_told_that_it_is_silent(self):
        self.say("broken", NEW)
        r = self.run_it(TART_UPGRADE_WAIT="3")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("MAY BE DOWN", r.stdout)
        self.assertEqual(self.run_it("--back").returncode, 75)
        self.assertEqual(self.version(), NEW)
        self.assert_ran(self.run_it("--back-from-silent"), "2.38.0", NEW)

    def test_the_work_goes_on_when_the_connection_drops(self):
        p = subprocess.Popen([SCRIPT, "mini"], env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertIn("tart 2.38.0", p.stdout.readline())
        p.stdout.close()
        p.wait(timeout=120)
        self.assertEqual((self.version(), self.read("runs"), self.loaded()), (NEW, NEW, 2))
        self.assertIn("after 10 calls", (self.home / "Library/Logs/mac-tart-upgrade.log").read_text())

    def test_a_download_that_is_not_the_pinned_one_or_not_signed_by_its_maker_changes_nothing(self):
        good = self.read("sha")
        self.say("sha", "0" * 64)
        self.assertIn("not the pinned one", self.run_it().stdout)
        self.assert_untouched()
        self.say("sha", good)
        self.say("team", "SOMEONE")
        self.assertIn("not signed by", self.run_it().stdout)
        self.assert_untouched()

    def test_back_with_nothing_to_go_back_from_or_to_changes_nothing(self):
        r = self.run_it("--back")
        self.assertEqual((r.returncode, "2.38.0 already" in r.stdout), (0, True), r.stdout + r.stderr)
        self.assert_untouched()
        (self.apps / "tart.app/Contents/MacOS/version").write_text(NEW)
        r = self.run_it("--back")
        self.assertEqual((r.returncode, self.read("pid"), self.loaded()), (1, self.pid, 2), r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
