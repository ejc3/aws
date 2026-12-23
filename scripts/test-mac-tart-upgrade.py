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

# The VM is a `sleep`; launchd starts the next one, with the Tart that is in place then, as the guest goes down.
TART = """#!/bin/bash
v=$(cat "$(dirname "$0")/version")
[ "$1" = --version ] && { echo "$v"; exit; }
echo "$v $*" >> "$FAKE/calls"
[ "$1" = exec ] || exit 0
[ ! -e "$FAKE/silent" ] || exit 1
[ "$(cat "$FAKE/runs")" != 2.38.0 ] || echo x >> "$FAKE/sockets"
case "$*" in
  *Runner*) cat "$FAKE/job" ;;
  *bootout*) echo off > "$FAKE/runners"; [ ! -e "$FAKE/late-job" ] || echo job > "$FAKE/job" ;;
  *bootstrap*) echo on > "$FAKE/runners" ;;
  *shutdown*) kill "$(cat "$FAKE/pid")"; "$FAKE/start" ;;
esac
"""
START = """#!/bin/bash
sleep 300 >/dev/null 2>&1 </dev/null &
echo $! > "$FAKE/pid"
"$HOME/Applications/tart.app/Contents/MacOS/tart" --version > "$FAKE/runs"
: > "$FAKE/sockets"
echo on > "$FAKE/runners"
"""
TOOLS = {
    "ssh": '#!/bin/bash\nwhile [ "$1" != /bin/bash ]; do shift; done\nexec "$@"\n',
    "launchctl": '#!/bin/bash\nprintf "\\tpid = %s\\n" "$(cat "$FAKE/pid")"\n',
    "lsof": '#!/bin/bash\nsed "s/.*/unix/" "$FAKE/sockets"\n',
    "curl": '#!/bin/bash\nwhile [ "$1" != -o ]; do shift; done\ncp "$FAKE/tart.tar.gz" "$2"\n',
    "shasum": '#!/bin/bash\nsed "s/^[0-9a-f]*/$(cat "$FAKE/sha")/" | sha256sum -c -\n',
    "codesign": '#!/bin/bash\n[ "$1" != -dv ] || echo "TeamIdentifier=$(cat "$FAKE/team")" >&2\n',
}


class Upgrade(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home, self.fake = Path(temp.name, "home"), Path(temp.name, "fake")
        self.apps = self.home / "Applications"
        for d in (self.apps, self.home / ".local/bin", self.fake / "bin"):
            d.mkdir(parents=True)
        self.app(self.apps / "tart.app", "2.38.0")
        self.app(self.fake / "tart.app", NEW)
        with tarfile.open(self.fake / "tart.tar.gz", "w:gz") as tar:
            tar.add(self.fake / "tart.app", "tart.app")
        self.say("sha", hashlib.sha256((self.fake / "tart.tar.gz").read_bytes()).hexdigest())
        self.say("team", "9M2P8L4D89")
        self.say("job", "none")
        for name, text in TOOLS.items():
            self.tool(self.fake / "bin" / name, text)
        self.tool(self.fake / "start", START)
        self.builds("slot 1: free\nslot 2: free")
        self.env = {**os.environ, "HOME": str(self.home), "FAKE": str(self.fake), "TART_UPGRADE_WAIT": "60",
                    "PATH": f"{self.fake}/bin:{os.environ['PATH']}"}
        subprocess.run([self.fake / "start"], env=self.env, check=True)
        self.addCleanup(lambda: subprocess.run(["kill", self.read("pid")], stderr=subprocess.DEVNULL))
        self.pid = self.read("pid")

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

    def run_it(self, *args):
        return subprocess.run([SCRIPT, "mini", *args], env=self.env, text=True, capture_output=True, timeout=120)

    def version(self, app="tart.app"):
        path = self.apps / app / "Contents/MacOS/version"
        return path.read_text() if path.exists() else None

    def assert_untouched(self):
        self.assertEqual((self.version(), self.read("pid"), self.read("runners")), ("2.38.0", self.pid, "on"))
        self.assertEqual([p.name for p in self.apps.iterdir()], ["tart.app"])

    def test_upgrade_restarts_the_vm_on_the_new_tart_and_back_undoes_it(self):
        r = self.run_it()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.version(), self.version("tart-previous.app"), self.read("runs")), (NEW, "2.38.0", NEW))
        self.assertNotEqual(self.read("pid"), self.pid)
        self.assertEqual(self.read("runners"), "on")
        self.assertIn("Sockets: 0, and 0 after 10 calls", r.stdout)
        # The guest is told by the Tart its VM runs on, and only after its runners took no more jobs.
        calls = self.read("calls").splitlines()
        down = next(i for i, c in enumerate(calls) if "shutdown" in c)
        self.assertTrue(calls[down].startswith("2.38.0 "))
        self.assertTrue(any("bootout" in c for c in calls[:down]))
        self.assertIn("already", self.run_it().stdout)

        r = self.run_it("--back")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.version(), self.version("tart-previous.app"), self.read("runs")), ("2.38.0", NEW, "2.38.0"))

    def test_nothing_changes_while_a_job_or_a_build_runs_or_the_vm_is_silent(self):
        for what, busy, idle in (
            ("a CI job runs", lambda: self.say("job", "job"), lambda: self.say("job", "none")),
            ("a build holds a slot", lambda: self.builds("slot 1: pid 7 since x: swift build\nslot 2: free"),
             lambda: self.builds("slot 1: free\nslot 2: free")),
            ("does not say", lambda: self.say("silent", ""), lambda: (self.fake / "silent").unlink()),
        ):
            for mode in ([], ["--check"]):
                with self.subTest(what=what, mode=mode):
                    busy()
                    r = self.run_it(*mode)
                    self.assertEqual(r.returncode, 75, r.stdout + r.stderr)
                    self.assertIn(what, r.stderr)
                    self.assert_untouched()
                    idle()
        self.assertEqual(self.run_it("--check").returncode, 0)
        self.assert_untouched()

    def test_a_job_taken_while_the_runners_go_off_puts_them_back(self):
        self.say("late-job", "")
        r = self.run_it()
        self.assertEqual(r.returncode, 75, r.stdout + r.stderr)
        self.assert_untouched()

    def test_a_download_that_is_not_the_pinned_one_or_not_signed_by_its_maker_changes_nothing(self):
        good = self.read("sha")
        self.say("sha", "0" * 64)
        self.assertNotEqual(self.run_it().returncode, 0)
        self.assert_untouched()
        self.say("sha", good)
        self.say("team", "SOMEONE")
        self.assertNotEqual(self.run_it().returncode, 0)
        self.assert_untouched()

    def test_back_without_a_previous_version_changes_nothing(self):
        self.assertEqual(self.run_it("--back").returncode, 1)
        self.assert_untouched()


if __name__ == "__main__":
    unittest.main()
