"""The owner's part (approver.py): accepting a program and approving one run. Offline:
python3 -S -B modules/family-recovery-key/tests/test_approver.py"""
import unittest

from made_up import Account, COMMIT, DEFINITION, DIGEST, Failed, NOW, OTHER, SETTINGS, TASK, approver


class ApproverTests(unittest.TestCase):
    def setUp(self):
        self.account = Account()

    def approvals(self):
        return [i for (about, _), i in self.account.dynamodb.items["approvals"].items() if about.startswith("task#")]

    def refused(self, event, why):
        before = len(self.approvals())
        with self.assertRaisesRegex(approver.Refused, why):
            self.account.owner(event)
        self.assertEqual(len(self.approvals()), before)
        self.assertIn("refused", self.account.messages[-1])

    def test_a_person_gets_the_code_in_the_window_and_nobody_by_message(self):
        event = {"op": "approve", "task": TASK, "purpose": "trial", "restore": "r_1", "environment": "stage", "pair": 2}
        self.account.accept()
        lines = []
        got = approver.answer(event, {**SETTINGS, "code_to": "person"}, self.account, NOW, lines.append)
        self.assertRegex(got["code"], r"^\w{8}$")
        self.assertNotIn(got["code"], "".join(self.account.messages) + "".join(lines))
        self.assertIn("The code is shown in the window", self.account.messages[-1])
        self.assertEqual(self.account.ask(got["code"])["status"], "ok")  # and it's the one that counts
        # with a machine that asks it's as before
        self.assertEqual(self.account.owner(event), {"sent": True})
        self.assertIn("CODE: ", self.account.messages[-1])

    def test_without_the_message_there_is_no_code_and_no_approval(self):
        event = {"op": "approve", "task": TASK, "purpose": "trial", "restore": "r_1", "environment": "stage", "pair": 2}
        self.account.accept()
        self.account.silent = True
        with self.assertRaises(Exception):
            approver.answer(event, {**SETTINGS, "code_to": "person"}, self.account, NOW, lambda _line: None)
        self.assertFalse([one for one, _ in self.account.dynamodb.items["approvals"] if one.startswith("task#")])

    def test_a_definition_that_keeps_a_right_of_the_system_is_refused(self):
        container = self.account.definition["containerDefinitions"][0]
        for given, good in (({"drop": ["ALL"], "add": []}, True), ({"drop": ["ALL"], "add": ["SYS_PTRACE"]}, False), ({"drop": ["CHOWN"]}, False), (None, False)):
            container["linuxParameters"] = {"initProcessEnabled": True, **({"capabilities": given} if given else {})}
            said = approver.definition_is(self.account.definition, "runner", SETTINGS, DIGEST, None)
            self.assertEqual(said, None if good else "its container's linuxParameters is not the expected one", given)

    def test_an_approval_is_for_one_task_and_its_code_is_only_in_the_message(self):
        self.account.accept()
        answered = self.account.owner({"op": "approve", "task": TASK, "purpose": "trial", "restore": "r_1", "environment": "stage", "pair": 2})
        self.assertEqual(answered, {"sent": True})
        message = self.account.messages[-1]
        for said in ("restore: r_1", "new pair: 2", "purpose: trial", f"task: {TASK}"):
            self.assertIn(said, message)
        code = message.split("CODE: ")[1][:8]
        entry, = self.approvals()
        self.assertNotIn(code, str(entry))
        self.assertEqual(entry["code"]["S"], approver.hashed(code, entry["id"]["S"]))
        self.assertEqual(code[-1], approver.check_of(code[:7]))

    def test_a_program_that_is_not_accepted_or_was_withdrawn_is_not_approved(self):
        event = {"op": "approve", "task": TASK, "purpose": "trial", "restore": "r_1", "environment": "stage", "pair": 2}
        self.refused(event, "not accepted")
        self.account.accept()
        self.account.owner({"op": "withdraw", "program": "runner", "definition": DEFINITION, "digest": DIGEST})
        self.refused(event, "not accepted, or was withdrawn")
        # and it is never accepted again
        with self.assertRaisesRegex(approver.Refused, "for good"):
            self.account.accept()

    def test_only_a_running_task_of_an_accepted_program_and_only_what_it_may_ask_for(self):
        self.account.accept()
        event = {"op": "approve", "task": TASK, "purpose": "trial", "restore": "r_1", "environment": "stage", "pair": 2}
        for change, why in [({"task": TASK[:-4]}, "task is missing"), ({"task": OTHER[:-1] + "c"}, "not running"),
                            ({"purpose": "drill"}, "trial or restore"), ({"purpose": "restore"}, "not approved for this purpose"),
                            ({"environment": "production"}, "this is stage"), ({"pair": 1}, "pair"), ({"restore": "a b"}, "restore")]:
            self.refused({**event, **change}, why)
        for given in ({"cpu": "4096"}, {"notKnownYet": "x"}, {"containerOverrides": [{"name": "restore", "environment": ["x"]}]}):
            was, self.account.tasks[TASK]["overrides"] = self.account.tasks[TASK]["overrides"], given
            self.refused(event, "overridden at its start")
            self.account.tasks[TASK]["overrides"] = was
        self.account.tasks[TASK]["containers"][0]["imageDigest"] = "sha256:" + "1" * 64
        self.refused(event, "not accepted")

    def test_each_acceptance_is_a_line_with_when_and_why_and_none_is_written_over(self):
        self.account.accept(now=NOW - 7200, why="first")
        self.account.accept(now=NOW - 60, why="after the rules changed")
        self.assertIn("why: after the rules changed", self.account.messages[-1])
        lines = sorted((entry, i["why"]["S"]) for (_, entry), i in self.account.dynamodb.items["approvals"].items())
        self.assertEqual(lines, [(f"accepted#{int(NOW - 7200):010d}", "first"), (f"accepted#{int(NOW - 60):010d}", "after the rules changed")])
        for why in ("", "two\nlines", "x" * 201, None):
            with self.assertRaisesRegex(approver.Refused, "why"):
                self.account.accept(why=why)

    def test_a_definition_that_is_not_the_reviewed_one_is_not_accepted(self):
        self.account.definition["containerDefinitions"][0]["environment"].append({"name": "NODE_OPTIONS", "value": "--inspect"})
        with self.assertRaisesRegex(approver.Refused, "environment is not the expected one"):
            self.account.accept()
        self.assertEqual(self.account.dynamodb.items["approvals"], {})

    def test_the_messages_say_from_when_a_trial_and_how_old_the_acceptance_is(self):
        self.account.accept(now=NOW - 7200)
        self.assertIn("counts for a trial from 2027-01-06 10:00 UTC", self.account.messages[-1])
        self.account.approve()
        self.assertIn(f"accepted 2 hours ago. It is said to be from {COMMIT}, checksum {DIGEST[7:23]}.\n", self.account.messages[-1])
        self.account.accept(now=NOW - 600)
        self.assertIn(f"said to be from {COMMIT}\n", self.account.messages[-1])
        self.account.approve()
        self.assertIn("accepted 10 minutes ago", self.account.messages[-1])

    def test_an_acceptance_says_from_which_commit(self):
        for commit in (None, "", "c0", "C0" * 20, "c0" * 20 + "\n", ["c0" * 20]):
            with self.assertRaisesRegex(approver.Refused, "commit"):
                self.account.owner({"op": "accept", "program": "runner", "definition": DEFINITION, "digest": DIGEST, "commit": commit, "why": "example"})
        self.assertEqual(self.account.dynamodb.items["approvals"], {})

    def test_a_machine_is_shown_the_code_on_staging_alone(self):
        event = {"op": "approve", "task": TASK, "purpose": "practice", "restore": "r_1", "environment": "stage", "pair": 2}
        self.account.accept()
        got = approver.answer(event, {**SETTINGS, "code_to": "machine"}, self.account, NOW, lambda _line: None)
        self.assertRegex(got["code"], r"^\w{8}$")
        self.assertNotIn(got["code"], "".join(self.account.messages))
        self.assertIn("The code went to the machine that approved this, on staging alone", self.account.messages[-1])
        (self.account.folder / "session-practice.json").write_text((self.account.folder / "session-trial.json").read_text())
        self.assertEqual(self.account.ask(got["code"], purpose="practice")["status"], "ok")
        env = {"APPROVALS": "a", "CLUSTER": "c", "PROGRAMS": "{}", "TRIAL_WAITS": "0", "CODE_TO": "machine"}
        self.assertEqual(approver.settings_of({**env, "ENVIRONMENT": "stage"})["code_to"], "machine")
        for elsewhere in ("production", "prod", "rehearsal", ""):
            with self.assertRaisesRegex(RuntimeError, "never shown a code"):
                approver.settings_of({**env, "ENVIRONMENT": elsewhere})
        self.assertEqual(approver.settings_of({**env, "ENVIRONMENT": "production", "CODE_TO": "message"})["trial_waits"], 0)

    def test_the_phone_says_first_whether_it_is_real(self):
        """The function writes this itself, so that it holds against whoever sends the owner a command."""
        self.assertEqual(set(approver.OPENS), set(approver.PURPOSES))
        for purpose in approver.PURPOSES:
            self.assertEqual("REAL" in approver.OPENS[purpose], purpose not in approver.MADE_UP, purpose)
            self.assertEqual("MADE-UP" in approver.OPENS[purpose], purpose in approver.MADE_UP, purpose)
        self.account.owner({"op": "accept", "program": "runner", "definition": DEFINITION, "digest": DIGEST, "commit": COMMIT, "why": "ejc3/aws#1"}, NOW)
        for purpose in ("practice", "trial"):
            self.account.approve(purpose=purpose)
            said = self.account.messages[-1]
            self.assertIn(approver.OPENS[purpose], said.split("\n")[0])
            self.assertLess(said.index("If nobody has asked you to do this just now, give the code to nobody"), said.index("CODE: "))

    def test_a_program_accepted_today_is_said_first_except_for_practice(self):
        words = "accepted only 2 hours ago. If you didn't expect that, don't pass on the code."
        self.account.accept(now=NOW - 7200)
        self.account.approve()
        self.assertIn(words, self.account.messages[-1].split("\n")[1])
        self.account.approve(purpose="practice")
        self.assertNotIn(words, self.account.messages[-1])
        old = type(self.account)()
        old.accept(now=NOW - 25 * 3600)
        old.approve()
        self.assertNotIn("accepted only", old.messages[-1])

    def test_nothing_is_written_if_the_message_is_not_taken(self):
        self.account.silent = True
        with self.assertRaises(Failed):
            self.account.accept()
        self.account.silent = False
        self.account.accept()
        self.account.silent = True
        with self.assertRaises(Failed):
            self.account.approve()
        self.assertEqual(self.approvals(), [])


if __name__ == "__main__":
    unittest.main()
