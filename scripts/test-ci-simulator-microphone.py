#!/usr/bin/env python3
"""The CI VM's simulator microphone decision (scripts/mac/ci/ci-simulator-microphone, dolphin-labs #4265) against a
stand-in TCC database with macOS's access table."""

import os
from pathlib import Path
import pwd
import sqlite3
import subprocess
import sys
import tempfile
import unittest

SOURCE = Path(__file__).with_name("mac") / "ci" / "ci-simulator-microphone"
CLIENT = "com.apple.CoreSimulator.SimulatorTrampoline"
# macOS's access table (macOS 14 and later; read from a CI VM's user database on 2026-12-05).
SCHEMA = """CREATE TABLE access (
    service        TEXT        NOT NULL,
    client         TEXT        NOT NULL,
    client_type    INTEGER     NOT NULL,
    auth_value     INTEGER     NOT NULL,
    auth_reason    INTEGER     NOT NULL,
    auth_version   INTEGER     NOT NULL,
    csreq          BLOB,
    policy_id      INTEGER,
    indirect_object_identifier_type    INTEGER,
    indirect_object_identifier         TEXT NOT NULL DEFAULT 'UNUSED',
    indirect_object_code_identity      BLOB,
    flags          INTEGER,
    last_modified  INTEGER     NOT NULL DEFAULT (CAST(strftime('%s','now') AS INTEGER)),
    pid            INTEGER,
    pid_version    INTEGER,
    boot_uuid      TEXT NOT NULL DEFAULT 'UNUSED',
    last_reminded  INTEGER     NOT NULL DEFAULT (CAST(strftime('%s','now') AS INTEGER)),
    PRIMARY KEY (service, client, client_type, indirect_object_identifier),
    FOREIGN KEY (policy_id) REFERENCES policies(id) ON DELETE CASCADE ON UPDATE CASCADE)"""
# The row actions/runner-images ships (configure-tccdb-macos.sh), all 17 columns.
GITHUB_ROW = ("kTCCServiceMicrophone", CLIENT, 0, 2, 0, 1, None, None, None, "UNUSED", None, None, 1576347152,
              None, None, "UNUSED", 1576347152)
OTHER = ("kTCCServiceMicrophone", "org.python.python", 0, 2, 0, 1, None, None, None, "UNUSED", None, None, 1700000000,
         None, None, "UNUSED", 1700000000)


class Microphone(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.db = self.root / "TCC.db"

    def make(self, *rows):
        with sqlite3.connect(str(self.db)) as connection:
            connection.execute(SCHEMA)
            connection.executemany(f"INSERT INTO access VALUES ({', '.join('?' * 17)})", rows)
        connection.close()

    def rows(self):
        with sqlite3.connect(str(self.db)) as connection:
            found = connection.execute("SELECT * FROM access ORDER BY client, client_type, service").fetchall()
        connection.close()
        return found

    def run_check(self, **env):
        environment = dict(os.environ, CI_TCC_DB=str(self.db), CI_TCC_USER="admin")
        environment.update(env)
        return subprocess.run([sys.executable, "-S", "-B", str(SOURCE)], capture_output=True, text=True,
                              env=environment, timeout=60)

    def test_a_missing_decision_is_written_as_githubs_images_ship_it_and_nothing_else_changes(self):
        self.make(OTHER)
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.rows(), [GITHUB_ROW, OTHER])
        self.assertRegex(result.stdout, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ ci-simulator-microphone: recorded the "
                                        r"simulator's microphone decision for admin \(was none\); a coreaudiod already "
                                        r"waiting on a prompt stays stuck until it is restarted\n$")

    def test_an_allowed_decision_is_left_alone_and_nothing_is_logged(self):
        self.make(GITHUB_ROW, OTHER)
        before = self.db.read_bytes()
        result = self.run_check()
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertEqual(self.db.read_bytes(), before)

    def test_a_second_run_writes_nothing(self):
        self.make(OTHER)
        self.assertEqual(self.run_check().returncode, 0)
        after_first = self.db.read_bytes()
        result = self.run_check()
        self.assertEqual((result.returncode, result.stdout), (0, ""))
        self.assertEqual(self.db.read_bytes(), after_first)

    def test_a_denied_or_undecided_decision_is_replaced_with_allowed(self):
        for value in (0, 1):
            with self.subTest(auth_value=value):
                if self.db.exists():
                    self.db.unlink()
                denied = ("kTCCServiceMicrophone", CLIENT, 0, value, 2, 1, None, None, None, "UNUSED", None, None,
                          1796500000, None, None, "UNUSED", 1796500000)
                self.make(denied)
                result = self.run_check()
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.rows(), [GITHUB_ROW])
                self.assertIn(f"(was auth_value {value})", result.stdout)

    def test_the_same_client_under_another_service_or_client_type_is_not_the_decision(self):
        camera = ("kTCCServiceCamera", CLIENT, 0, 2, 0, 1, None, None, None, "UNUSED", None, None, 1, None, None,
                  "UNUSED", 1)
        by_path = ("kTCCServiceMicrophone", CLIENT, 1, 2, 0, 1, None, None, None, "UNUSED", None, None, 1, None, None,
                   "UNUSED", 1)
        self.make(camera, by_path)
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.rows(), [camera, GITHUB_ROW, by_path])

    def test_no_database_yet_creates_none_and_says_so(self):
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.db.exists())
        self.assertIn("no TCC database for admin yet; the next run tries again", result.stdout)

    def test_the_users_own_database_by_default(self):
        me = pwd.getpwuid(os.getuid())
        environment = dict(os.environ, CI_TCC_USER=me.pw_name)
        environment.pop("CI_TCC_DB", None)
        expected = Path(me.pw_dir) / "Library/Application Support/com.apple.TCC/TCC.db"
        if expected.exists():
            self.skipTest("this machine has a real TCC database; the default path is not exercised here")
        result = subprocess.run([sys.executable, "-S", "-B", str(SOURCE)], capture_output=True, text=True,
                                env=environment, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"no TCC database for {me.pw_name} yet", result.stdout)
        self.assertFalse(expected.exists())

    def test_an_unknown_user_or_a_database_it_cannot_write_fails_with_a_reason(self):
        environment = dict(os.environ, CI_TCC_USER="no-such-user-for-this-test")
        environment.pop("CI_TCC_DB", None)
        result = subprocess.run([sys.executable, "-S", "-B", str(SOURCE)], capture_output=True, text=True,
                                env=environment, timeout=60)
        self.assertEqual(result.returncode, 1)
        self.assertIn("no user no-such-user-for-this-test", result.stdout)
        # A database without macOS's access table (or one sqlite cannot write) is reported, not crashed on.
        with sqlite3.connect(str(self.db)) as connection:
            connection.execute("CREATE TABLE other (x)")
        connection.close()
        result = self.run_check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("cannot record the simulator's microphone decision for admin: no such table: access",
                      result.stdout)
        self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main(buffer=True)
