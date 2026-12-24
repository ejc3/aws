#!/usr/bin/env python3
"""scripts/family-mcp-stage-list.py against stand-ins for aws and terraform: each command writes what it says, a mistake writes
nothing, and no address or secret is ever printed or on a command line."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parent / "family-mcp-stage-list.py"
SETTINGS, FAMILYS = "workers-stage/family-mcp-people", "constellation/nonprod/family-service"
SECRET, NEW = "s" * 48, "n" * 48
CHECK, ANN, BO = ("check-abc@family-smoke.invalid", "ann@example.com", "Bo@example.com")

FAKE_AWS = r'''#!/usr/bin/env python3
import json, os, sys
root, args = os.environ["FAKE"], sys.argv[1:]
with open(root + "/calls", "a") as f:
    f.write(json.dumps(args) + "\n")
if args[:2] == ["sts", "assume-role"]:
    print(json.dumps({"Credentials": {"AccessKeyId": "in-family", "SecretAccessKey": "x", "SessionToken": "y"}}))
    sys.exit()
arg = lambda name: args[args.index(name) + 1] if name in args else None
name = arg("--secret-id")
here = name == "constellation/nonprod/family-service"
if here != (os.environ.get("AWS_ACCESS_KEY_ID") == "in-family") or here and {"AWS_PROFILE", "AWS_DEFAULT_PROFILE"} & set(os.environ):
    sys.exit("AccessDeniedException: the wrong account")
if os.environ.get("REFUSE") == args[1] or here and os.environ.get("REFUSE") == "familys":
    sys.exit("An error occurred (AccessDeniedException)")
if here and args[1] != "put-secret-value":
    sys.exit("An error occurred (AccessDeniedException): only written, never read")
if os.path.exists(root + "/all"):
    sys.exit("Could not connect to the endpoint URL")
path = root + "/" + name.replace("/", "_")
kept = name == "workers-stage/family-mcp-people"
if args[1] == "get-secret-value":
    if not os.path.exists(path):
        sys.exit("An error occurred (ResourceNotFoundException): Secrets Manager can't find the specified secret"
                 + (" value for staging label: AWSCURRENT" if os.environ.get("CONTAINER", "yes") == "yes" else "."))
    said = json.load(open(root + "/stale" if kept and os.path.exists(root + "/stale") else path))
    if said["value"] == "DENIED":
        sys.exit("An error occurred (AccessDeniedException)")
    print(json.dumps(said))
    if kept and os.environ.get("MEANWHILE"):  # somebody else's change, right after this one read
        json.dump({"value": os.environ["MEANWHILE"], "version": "theirs"}, open(path, "w"))
elif args[1] == "put-secret-value":
    new = {"value": open(arg("--secret-string")[len("file://"):]).read(), "version": "v" + str(os.getpid())}
    json.dump(new, open(path if not arg("--version-stages") else path + "." + new["version"], "w"))
    print(new["version"])
    if here and os.environ.get("LATER") and not os.path.exists(root + "/later"):  # somebody else's change, while this one is sent
        open(root + "/later", "w").close()
        json.dump({"value": os.environ["LATER"], "version": "theirs"}, open(root + "/workers-stage_family-mcp-people", "w"))
elif args[1] == "update-secret-version-stage":
    if os.environ.get("AWS_MAX_ATTEMPTS") != "1":
        sys.exit("tried more than once, a change that was made is refused")
    if os.environ.get("LOST") == "before":
        sys.exit("Could not connect to the endpoint URL")
    if json.load(open(path))["version"] != arg("--remove-from-version-id") or arg("--version-stage") != "AWSCURRENT":
        sys.exit("An error occurred (InvalidParameterException): the staging label is attached to another version")
    if os.environ.get("STALE"):  # for a while, reads answer as before
        json.dump(json.load(open(path)), open(root + "/stale", "w"))
    os.replace(path + "." + arg("--move-to-version-id"), path)
    if os.environ.get("LOST") in ("after", "all"):
        open(root + "/" + os.environ["LOST"], "w").close()
        sys.exit("Read timeout on endpoint URL")
    if os.environ.get("STOP"):
        import signal
        os.kill(os.getppid(), getattr(signal, os.environ["STOP"]))
        import time
        time.sleep(0.2)
'''


class ListTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        for name, text in (("aws", FAKE_AWS), ("terraform", "#!/bin/sh\necho '{\"account_id\": \"family\"}'\n")):
            (self.root / name).write_text(text)
            (self.root / name).chmod(0o755)
        self.put("workers-stage/family-mcp", {"FAMILY_SERVICE_SECRET": SECRET})
        self.put("family-stage/check", {"FAMILY_CHECK": f"{CHECK} 12345678"})

    def file(self, name):
        return self.root / name.replace("/", "_")

    def put(self, name, value):
        text = value if isinstance(value, str) else json.dumps(value)
        self.file(name).write_text(json.dumps({"value": text, "version": "v0"}))

    def have(self, listed, **more):
        self.put(SETTINGS, {"FAMILY_SERVICE_SECRET": SECRET, "FAMILY_MCP_ALLOWED": listed, **more})

    def now(self, name=SETTINGS):
        path = self.file(name)
        return json.loads(json.loads(path.read_text())["value"]) if path.exists() else None

    def run_it(self, command, typed="", ok=True, private=(), after=None, **more):
        before = self.file(SETTINGS).read_text() if self.file(SETTINGS).exists() else None
        env = {"PATH": f"{self.root}:{os.environ['PATH']}", "FAKE": str(self.root), "HOME": str(self.root), **more}
        done = subprocess.run([sys.executable, "-B", str(SCRIPT), command], input=typed, capture_output=True, text=True, env=env)
        said = done.stdout + done.stderr
        self.assertEqual(done.returncode == 0, ok, said)
        calls = (self.root / "calls").read_text() if (self.root / "calls").exists() else ""
        for word in (SECRET, NEW, CHECK, ANN, BO, "12345678", typed.strip() or SECRET, *private):
            self.assertNotIn(word, said)
            self.assertNotIn(word, calls)
        if not ok:
            left = self.file(SETTINGS).read_text() if self.file(SETTINGS).exists() else None
            self.assertEqual(left, after or before, "a refusal writes nothing")
        else:
            self.assertEqual(self.now(FAMILYS), self.now(), "Family's API has what is kept here")
        return said

    def test_starting_lists_the_checking_account_alone_and_only_once(self):
        self.run_it("start")
        self.assertEqual(self.now(), {"FAMILY_SERVICE_SECRET": SECRET, "FAMILY_MCP_ALLOWED": CHECK})
        self.assertIn("already", self.run_it("start", ok=False))

    def test_adding_keeps_everything_else_there(self):
        self.have(CHECK, OTHER="kept")
        self.run_it("add", ANN + "\n")
        self.assertEqual(self.now(), {"FAMILY_SERVICE_SECRET": SECRET, "FAMILY_MCP_ALLOWED": f"{CHECK},{ANN}", "OTHER": "kept"})
        self.assertIn("already", self.run_it("add", ANN.upper(), ok=False))

    def test_adding_after_nobody_makes_a_list_the_api_takes(self):
        self.have(CHECK)
        self.run_it("close")
        self.assertEqual(self.now()["FAMILY_MCP_ALLOWED"], "nobody")
        self.run_it("add", ANN)
        self.assertEqual(self.now()["FAMILY_MCP_ALLOWED"], ANN)

    def test_removing_takes_that_person_off_however_the_list_is_written(self):
        self.have(f"{CHECK}, {ANN};\n{BO}")
        self.run_it("remove", BO.lower())
        self.assertEqual(self.now()["FAMILY_MCP_ALLOWED"], f"{CHECK},{ANN}")
        self.run_it("remove", ANN)
        self.run_it("remove", CHECK)
        self.assertEqual(self.now()["FAMILY_MCP_ALLOWED"], "nobody")

    def test_removing_someone_who_is_not_there_says_so_and_fails(self):
        self.have(CHECK)
        self.assertIn("NOT ON THE LIST", self.run_it("remove", ANN, ok=False))

    def test_a_mistyped_address_writes_nothing(self):
        self.have(CHECK)
        for typed in ("", "ann", "ann@example", "a@example.com,b@example.com", "nobody"):
            self.run_it("add", typed + "\n", ok=False)

    def test_the_new_secret_keeps_the_list_and_a_bad_one_writes_nothing(self):
        self.have(f"{CHECK},{ANN}")
        self.put("workers-stage/family-mcp", {"FAMILY_SERVICE_SECRET": NEW})
        self.run_it("secret")
        self.assertEqual(self.now(), {"FAMILY_SERVICE_SECRET": NEW, "FAMILY_MCP_ALLOWED": f"{CHECK},{ANN}"})
        for bad in ({"FAMILY_SERVICE_SECRET": ""}, {}, "null", "DENIED", {"FAMILY_SERVICE_SECRET": "null"}):
            self.put("workers-stage/family-mcp", bad)
            self.run_it("secret", ok=False)

    def test_the_checking_account_comes_back_after_everyone_was_turned_out(self):
        self.have(f"{CHECK},{ANN}")
        self.run_it("close")
        self.run_it("check")
        self.assertEqual(self.now()["FAMILY_MCP_ALLOWED"], CHECK)
        self.assertIn("already", self.run_it("check", ok=False))

    def test_somebody_elses_change_in_between_is_never_undone(self):
        for command, typed in (("add", BO), ("remove", ANN), ("close", ""), ("secret", "")):
            self.have(f"{CHECK},{ANN}")
            theirs = json.dumps({"FAMILY_SERVICE_SECRET": SECRET, "FAMILY_MCP_ALLOWED": CHECK})
            said = self.run_it(command, typed, ok=False, MEANWHILE=theirs, after=json.dumps({"value": theirs, "version": "theirs"}))
            self.assertIn("NOTHING WAS CHANGED", said, command)

    def test_a_change_that_does_not_reach_familys_api_says_so_until_it_is_sent(self):
        self.have(f"{CHECK},{ANN}")
        self.run_it("send")
        kept = {"FAMILY_SERVICE_SECRET": SECRET, "FAMILY_MCP_ALLOWED": CHECK}
        env = {"PATH": f"{self.root}:{os.environ['PATH']}", "FAKE": str(self.root), "HOME": str(self.root), "REFUSE": "familys"}
        done = subprocess.run([sys.executable, "-B", str(SCRIPT), "remove"], input=ANN, capture_output=True, text=True, env=env)
        self.assertEqual(done.returncode, 1)
        self.assertIn("MAY STILL GO BY THE OLD LIST", done.stderr)
        self.assertNotIn("Written", done.stdout)
        self.assertEqual((self.now(), self.now(FAMILYS)["FAMILY_MCP_ALLOWED"]), (kept, f"{CHECK},{ANN}"))
        self.run_it("send")
        self.assertEqual(self.now(FAMILYS), kept)

    def test_a_read_that_still_answers_as_before_never_sends_the_old_list(self):
        self.have(f"{CHECK},{ANN}")
        self.run_it("remove", ANN, STALE="yes")
        self.assertEqual(self.now(FAMILYS)["FAMILY_MCP_ALLOWED"], CHECK)

    def test_the_same_command_again_sends_what_did_not_get_there(self):
        self.have(f"{CHECK},{ANN}")
        self.run_it("send")
        for command, typed, there in (("remove", ANN, CHECK), ("add", BO, f"{CHECK},{BO}")):
            env = {"PATH": f"{self.root}:{os.environ['PATH']}", "FAKE": str(self.root), "HOME": str(self.root), "REFUSE": "familys"}
            self.assertEqual(subprocess.run([sys.executable, "-B", str(SCRIPT), command], input=typed, capture_output=True, text=True, env=env).returncode, 1)
            self.assertNotEqual(self.now(FAMILYS)["FAMILY_MCP_ALLOWED"], there)
            self.assertIn("sent to Family's API again", self.run_it(command, typed, ok=False))
            self.assertEqual(self.now(FAMILYS)["FAMILY_MCP_ALLOWED"], there)
        self.put(FAMILYS, "old")
        self.run_it("start", ok=False)
        self.assertEqual(self.now(FAMILYS), self.now())

    def test_a_change_whose_answer_was_lost_is_never_said_to_be_none(self):
        self.have(f"{CHECK},{ANN}")
        self.run_it("remove", ANN, LOST="after")
        self.assertEqual(self.now(FAMILYS)["FAMILY_MCP_ALLOWED"], CHECK)
        said = self.run_it("add", BO, ok=False, LOST="before")
        self.assertIn("NOT KNOWN", said)
        self.assertNotIn("NOTHING WAS CHANGED", said)

    def test_a_profile_set_here_is_not_used_in_the_family_account(self):
        self.have(CHECK)
        for profile in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
            self.run_it("send", **{profile: "mine"})

    def test_no_answer_at_all_is_said_to_be_unknown(self):
        self.have(f"{CHECK},{ANN}")
        self.file(FAMILYS).write_text(self.file(SETTINGS).read_text())
        env = {"PATH": f"{self.root}:{os.environ['PATH']}", "FAKE": str(self.root), "HOME": str(self.root), "LOST": "all"}
        done = subprocess.run([sys.executable, "-B", str(SCRIPT), "remove"], input=ANN, capture_output=True, text=True, env=env)
        self.assertEqual(done.returncode, 1)
        self.assertIn("NOT KNOWN", done.stderr)

    def test_a_connection_that_ends_does_not_stop_a_change_and_an_interrupt_says_what_to_do(self):
        self.have(f"{CHECK},{ANN}")
        self.run_it("remove", ANN, STOP="SIGHUP")
        self.assertEqual(self.now(FAMILYS)["FAMILY_MCP_ALLOWED"], CHECK)
        self.have(f"{CHECK},{ANN}")
        env = {"PATH": f"{self.root}:{os.environ['PATH']}", "FAKE": str(self.root), "HOME": str(self.root), "STOP": "SIGINT"}
        done = subprocess.run([sys.executable, "-B", str(SCRIPT), "remove"], input=ANN, capture_output=True, text=True, env=env)
        self.assertEqual(done.returncode, 1)
        self.assertIn("run send", done.stderr)
        self.assertNotIn("Traceback", done.stderr)

    def test_a_kept_list_with_a_bad_entry_is_never_sent(self):
        self.have(f"{CHECK},somebody")
        self.assertIn("not an address", self.run_it("send", ok=False))
        self.assertFalse(self.file(FAMILYS).exists())

    def test_the_last_change_here_is_the_last_there_when_two_are_sent_at_once(self):
        self.have(f"{CHECK},{ANN}")
        theirs = {"FAMILY_SERVICE_SECRET": SECRET, "FAMILY_MCP_ALLOWED": CHECK}
        self.run_it("add", BO, LATER=json.dumps(theirs))
        self.assertEqual(self.now(FAMILYS), theirs)

    def test_a_missing_or_blank_list_is_a_mistake_and_not_an_empty_one(self):
        for blank in ({}, {"FAMILY_MCP_ALLOWED": " "}, {"FAMILY_MCP_ALLOWED": ","}, {"FAMILY_MCP_ALLOWED": None}):
            self.put(SETTINGS, {"FAMILY_SERVICE_SECRET": SECRET, **blank})
            for command in ("add", "remove", "check", "secret"):
                self.assertIn("no list", self.run_it(command, ANN, ok=False), command)
        self.run_it("close")
        self.assertEqual(self.now()["FAMILY_MCP_ALLOWED"], "nobody")

    def test_a_list_with_a_bad_entry_is_not_written_again(self):
        self.have(f"{CHECK},somebody")
        for command, typed in (("add", ANN), ("remove", CHECK), ("secret", "")):
            self.assertIn("not an address", self.run_it(command, typed, ok=False), command)

    def test_every_command_but_start_needs_settings(self):
        for command in ("add", "remove", "close", "check", "secret", "send"):
            self.assertIn("start first", self.run_it(command, ANN, ok=False), command)

    def test_settings_that_cannot_be_read_are_never_started_anew(self):
        self.put(SETTINGS, "DENIED")
        for command in ("start", "add", "remove", "close", "check", "secret"):
            path = self.file(SETTINGS)
            env = {"PATH": f"{self.root}:{os.environ['PATH']}", "FAKE": str(self.root), "HOME": str(self.root)}
            before = path.read_text()
            done = subprocess.run([sys.executable, "-B", str(SCRIPT), command], input=ANN, capture_output=True, text=True, env=env)
            self.assertEqual((done.returncode, path.read_text()), (1, before), command)
            self.assertIn("AccessDenied", done.stderr)
        # A container that is not there is not one that is empty.
        self.file(SETTINGS).unlink()
        self.assertIn("ResourceNotFound", self.run_it("start", ok=False, CONTAINER="no"))

    def test_a_write_that_fails_says_nothing_of_what_was_in_it(self):
        self.assertIn("AccessDenied", self.run_it("start", ok=False, REFUSE="put-secret-value"))
        self.have(f"{CHECK},{ANN}")
        for refused in ("put-secret-value", "update-secret-version-stage"):
            self.assertIn("AccessDenied", self.run_it("add", BO, ok=False, REFUSE=refused))

    def test_a_secret_that_is_not_what_it_should_be_is_not_repeated(self):
        self.have(CHECK)
        self.put("workers-stage/family-mcp", "not-json-but-private")
        self.assertIn("does not hold", self.run_it("secret", ok=False, private=("not-json-but-private",)))

    def test_at_a_terminal_an_address_is_asked_for_twice_and_never_shown(self):
        spec = importlib.util.spec_from_file_location("listing", SCRIPT)
        listing = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(listing)
        with mock.patch.object(listing.sys, "stdin", mock.Mock(isatty=lambda: True)):
            for said, right in (([ANN, ANN], True), ([ANN, "anne@example.com"], False)):
                with mock.patch.object(listing.getpass, "getpass", side_effect=said):
                    if right:
                        self.assertEqual(listing.address(twice=True), ANN)
                    else:
                        with self.assertRaisesRegex(listing.Stop, "not the same"):
                            listing.address(twice=True)


if __name__ == "__main__":
    unittest.main(buffer=True)
