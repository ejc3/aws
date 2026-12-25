"""The handing-out function (handout.py): one session, to the one task approved. The check of who is calling is not decided yet,
so these tests give the function a stand-in for it, and one test holds that the real one refuses. Offline:
python3 -S -B modules/family-recovery-key/tests/test_handout.py"""
from datetime import datetime, timezone
import json
import unittest
from unittest import mock

from made_up import Account, approver, DEFINITION, headers, DIGEST, NOW, OTHER, PROGRAMS, SETTINGS, TASK, handout


class HandOutTests(unittest.TestCase):
    def setUp(self):
        self.account = Account()
        self.account.accept()

    def refused(self, answered, status="refused"):
        self.assertEqual(answered["status"], status)
        self.assertEqual(self.account.assumed, [], "no session is made")

    def test_one_approval_gives_one_session_that_ends_an_hour_later(self):
        got = self.account.ask(self.account.approve())
        self.assertEqual(got["status"], "ok")
        self.assertEqual(got["session"]["Expiration"], "2027-01-05T13:00:00Z")
        asked, = self.account.assumed
        self.assertEqual((asked["RoleArn"], asked["DurationSeconds"]), (SETTINGS["role"], 3600))
        self.assertRegex(asked["SourceIdentity"], r"^approval-[0-9a-f]{32}$")
        self.assertRegex(asked["SourceIdentity"], r"^approval-[0-9a-f]{32}$")
        self.assertRegex(asked["RoleSessionName"], r"^restore-[A-Za-z0-9_-]{1,40}$")  # AWS takes 64 characters of these
        self.assertIn('"2027-01-05T13:00:00Z"', asked["Policy"])
        self.assertIn("being handed out", self.account.messages[-1])

    def whole(self, pair=3, restore="r_one", now=NOW, task=TASK):
        """A whole restore, approved and asked for."""
        self.account.tasks[task]["startedAt"] = datetime.fromtimestamp(now - 600, timezone.utc)
        return self.account.ask(self.account.approve(purpose="restore", pair=pair, restore=restore, now=now, task=task), purpose="restore", now=now, task=task)

    def test_a_whole_restore_gets_the_one_pair_that_was_approved(self):
        self.assertEqual(self.whole(3)["status"], "ok")
        policy = json.loads(self.account.assumed[-1]["Policy"])
        self.assertEqual((policy["Statement"][0]["Sid"], policy["Statement"][0]["Names"]), ("restore", "lr3_*"))
        self.assertIn("new pair: 3\n", self.account.messages[-1])
        self.assertIn("Open the new pair only after that time", self.account.messages[-1])
        self.assertNotIn("TRY", self.account.messages[-1])

    def test_a_number_is_given_to_one_restore_and_for_a_day(self):
        self.assertEqual(self.whole(3)["status"], "ok")
        self.assertEqual(self.whole(3, now=NOW + 23 * 3600)["status"], "ok")  # the same restore goes on
        for how in ({"restore": "r_two", "now": NOW + 2 * 3600}, {"restore": "r_two", "now": NOW + 40 * 86400}, {"now": NOW + 24 * 3600}, {"now": NOW + 40 * 86400}):
            before = len(self.account.assumed)
            self.assertEqual(self.whole(3, **how)["status"], "number", how)
            self.assertEqual(len(self.account.assumed), before)
            self.assertIn("the new pair's number is no good any more", self.account.messages[-1])
        self.assertEqual(self.whole(4, restore="r_two", now=NOW + 30 * 3600)["status"], "ok")
        # a trial opens single copies, and takes no number from anybody
        self.assertEqual(self.account.ask(self.account.approve(pair=3, restore="r_three"))["status"], "ok")
        self.assertEqual({key[0] for key in self.account.dynamodb.items["uses"] if key[0].startswith("pair#")}, {"pair#stage#3", "pair#stage#4"})

    def test_two_restores_at_once_never_get_one_number(self):
        code, other = self.account.approve(purpose="restore", pair=3, restore="r_one"), self.account.approve(purpose="restore", pair=3, restore="r_two", task=OTHER)
        real, given = self.account.dynamodb.get_item, []
        # both have looked before either writes
        self.account.dynamodb.get_item = lambda **asked: {} if asked["Key"].get("id", {}).get("S", "").startswith("pair#") else real(**asked)
        for code, task in ((code, TASK), (other, OTHER)):
            given.append(self.account.ask(code, purpose="restore", task=task)["status"])
        self.assertEqual(given, ["ok", "refused"])

    def test_a_try_of_the_way_opens_no_copy_and_says_so(self):
        for pair, name in ((900001, "way"), (999999, "way"), (900000, "restore")):
            given = self.whole(pair, restore=f"r_{pair}")
            self.assertEqual((given["status"], given["try"]), ("ok", name == "way"))
            statement = json.loads(self.account.assumed[-1]["Policy"])["Statement"][0]
            self.assertEqual((statement["Sid"], statement["Names"]), (name, f"lr{pair}_*"))
            for message in self.account.messages[-2:]:  # the approval's and the use's
                self.assertEqual(", A TRY OF THE WAY that opens no copy: " in message, name == "way")
            self.assertEqual("REAL" in self.account.messages[-2], name != "way")  # the approval's
        self.assertEqual(self.whole(2, restore="r_first")["status"], "ok", "a try takes no number from a real restore")
        self.assertNotIn("try", self.account.ask(self.account.approve(restore="r_other")))

    def test_a_number_that_does_not_read_goes_into_no_policy(self):
        for wrong in ("0", "1", "03", "3_*", "3\",\"*", "1000000", "-3", "3.0", ""):
            code = self.account.approve(purpose="restore", pair=3)
            next(i for i in self.account.dynamodb.items["approvals"].values() if i["about"]["S"].startswith("task#"))["pair"] = {"N": wrong}
            self.refused(self.account.ask(code, purpose="restore"), "refused")
            self.assertIn("the new pair's number does not read", self.account.messages[-1])

    def test_without_an_approval_it_is_refused(self):
        self.refused(self.account.ask("ABCDEFGW"), "none")

    def test_with_an_ended_approval_it_is_refused(self):
        code = self.account.approve()
        self.refused(self.account.ask(code, now=NOW + 900), "ended")
        self.assertEqual(self.account.ask(self.account.approve(), now=NOW + 899)["status"], "ok")

    def test_with_an_approval_for_another_run_it_is_refused(self):
        code = self.account.approve(task=TASK)
        self.refused(self.account.ask(code, task=OTHER), "none")

    def test_a_second_use_is_refused(self):
        code = self.account.approve()
        self.assertEqual(self.account.ask(code)["status"], "ok")
        self.account.assumed.clear()
        self.refused(self.account.ask(code), "spent")

    def test_a_wrong_code_spends_the_approval(self):
        code = self.account.approve()
        other = self.account.approve(task=OTHER)
        self.refused(self.account.ask(other), "wrong")
        self.assertIn("WRONG CODE", self.account.messages[-1])
        self.refused(self.account.ask(code), "spent")

    def test_every_message_of_both_functions_begins_the_same(self):
        # modules/family-alerts passes to Telegram only what begins so
        code = self.account.approve()
        was, self.account.statement = self.account.statement, None
        self.account.ask("ABCDEFGW")  # refused
        self.account.statement = was
        other = self.account.approve(task=OTHER)
        self.account.ask(other)  # a wrong code
        self.account.ask(code)  # spent
        self.account.approve()
        self.account.ask(self.account.approve(restore="r_two"), now=NOW + 900)  # ended
        self.account.ask(self.account.approve(restore="r_three"))  # handed out
        self.account.owner({"op": "withdraw", "program": "runner", "definition": DEFINITION, "digest": DIGEST})
        with self.assertRaises(Exception):
            self.account.approve()  # refused
        said = "\n---\n".join(self.account.messages)
        for words in ("was accepted", "Approve this only", "REFUSED", "WRONG CODE", "spent", "ended", "being handed out", "withdrawn",
                      "was refused"):
            self.assertIn(words, said)
        for message in self.account.messages:
            self.assertTrue(message.startswith("Family recovery key (stage): "), message)

    def test_a_later_approval_replaces_the_earlier_one(self):
        first = self.account.approve(now=NOW - 60)
        second = self.account.approve(now=NOW)
        self.assertIn("approval 2 for this step", self.account.messages[-1])
        self.assertIn("replaces approval 1", self.account.messages[-1])
        # the earlier code is a wrong code now: it spends the later approval, and both are dead
        self.refused(self.account.ask(first), "wrong")
        self.refused(self.account.ask(second), "spent")

    def test_an_approval_replaced_while_it_is_being_used_is_not_used(self):
        code = self.account.approve()
        real = self.account.publish

        def replaced_meanwhile(message):
            real(message)
            if "being handed out" in message:
                self.account.publish = real
                self.account.approve()

        self.account.publish = replaced_meanwhile
        self.refused(self.account.ask(code))
        self.assertEqual(self.account.dynamodb.items["uses"], {})

    def rehearse(self):
        """The task under test is the rehearsal's own: another family, another role, and its program is told so."""
        own = {"family": "example-restore-rehearsal", "role": "arn:aws:iam::111122223333:role/example-restore-rehearsal", "containers": ["rehearsal"], "purposes": ["rehearsal"]}
        definition = DEFINITION.replace("example-restore-keys", "example-restore-rehearsal")
        self.account.definition.update(taskDefinitionArn=definition, family=own["family"], taskRoleArn=own["role"])
        self.account.definition["containerDefinitions"][0]["environment"][0]["value"] = "rehearsal"
        self.account.definition["containerDefinitions"][0]["name"] = "rehearsal"  # by that name alone a machine may attach to it
        for task in self.account.tasks.values():
            task["taskDefinitionArn"] = definition
            task["containers"][0]["name"], task["overrides"] = "rehearsal", {"containerOverrides": [{"name": "rehearsal"}]}
        self.account.statement = self.account.rules("off", None)  # it doesn't ask about the rules: nothing it opens or writes is real
        (self.account.folder / "session-rehearsal.json").write_text('{"for": "rehearsal", "end": "@END@", "pair": "@PAIR@"}')
        settings = {**SETTINGS, "programs": {**PROGRAMS, "rehearsal": own}}
        self.enterContext(mock.patch.dict(SETTINGS, settings))
        self.account.owner({"op": "accept", "program": "rehearsal", "definition": definition, "digest": DIGEST, "why": "ejc3/aws#1"}, NOW)
        return settings

    def test_a_rehearsal_takes_the_made_up_role_for_its_own_task(self):
        settings = self.rehearse()
        code = self.account.approve(purpose="rehearsal", environment="rehearsal")
        self.assertIn("\nenvironment: rehearsal\n", self.account.messages[-1])
        self.assertTrue(self.account.messages[-1].startswith("Family recovery key (stage), REHEARSAL with made-up households: MADE-UP data, nothing real is opened.\nIf nobody has asked you"))
        got = self.account.ask(code, purpose="rehearsal", settings=settings)
        self.assertEqual(got["status"], "ok")
        asked, = self.account.assumed
        self.assertEqual(asked["RoleArn"], SETTINGS["practice_role"])
        self.assertIn("rehearsal", asked["Policy"])
        self.assertIn('"pair": "2"', asked["Policy"])  # as it was approved: only that pair's locks
        self.assertIn("\nenvironment: rehearsal\n", self.account.messages[-1])
        self.assertIn("\npurpose: rehearsal\n", self.account.messages[-1])
        self.assertTrue(self.account.messages[-1].startswith("Family recovery key (stage), REHEARSAL with made-up households: the session"))
        self.assertEqual([one[0] for one in self.account.dynamodb.items["uses"] if one[0].startswith("restore#")], ["restore#rehearsal#rehearsal#r_example"])

    def test_a_message_begins_by_saying_when_nothing_real_is_opened(self):
        for purpose, words in (("practice", "Family recovery key (stage), PRACTICE with made-up copies: MADE-UP data"), ("trial", "Family recovery key (stage): a REAL copy")):
            self.account.approve(purpose=purpose)
            self.assertTrue(self.account.messages[-1].startswith(words), purpose)

    def test_the_rehearsals_task_gets_nothing_else(self):
        settings = self.rehearse()
        for purpose in ("practice", "trial", "restore"):
            self.assertRaisesRegex(approver.Refused, "not approved for this purpose", self.account.approve, purpose=purpose, environment="rehearsal")
            self.assertRaisesRegex(approver.Refused, "this is rehearsal", self.account.approve, purpose=purpose, environment="stage")
        self.assertRaisesRegex(approver.Refused, "this is rehearsal", self.account.approve, purpose="rehearsal", environment="stage")
        # and with a rehearsal's approval in hand it asks for something else
        code = self.account.approve(purpose="rehearsal", environment="rehearsal")
        for purpose in ("practice", "trial", "restore"):
            self.assertNotEqual(self.account.ask(code, purpose=purpose, settings=settings)["status"], "ok", purpose)
        self.assertEqual(self.account.assumed, [])

    def test_the_hand_out_looks_again_whatever_was_approved(self):
        """As if the approving function had let through what it refuses."""
        strict = self.rehearse()
        loose = {**strict, "programs": {**strict["programs"], "rehearsal": {**strict["programs"]["rehearsal"], "purposes": ["rehearsal", "trial"]}}}
        self.account.statement = self.account.rules("on", "2027-01-01T00:00:00Z")  # or a trial is refused for that alone
        with mock.patch.dict(SETTINGS, loose):
            code = self.account.approve(purpose="trial", environment="rehearsal")
        self.refused(self.account.ask(code, purpose="trial", settings=strict))
        self.assertIn("gets no session for this purpose", self.account.messages[-1])
        code = self.account.approve(purpose="rehearsal", environment="rehearsal")
        for key, item in self.account.dynamodb.items["approvals"].items():
            if "environment" in item:
                item["environment"] = {"S": "stage"}
        self.refused(self.account.ask(code, purpose="rehearsal", settings=strict))
        self.assertIn("another program or environment", self.account.messages[-1])
        self.assertEqual(self.account.assumed, [])

    def test_no_other_task_gets_a_rehearsals_session(self):
        own = {"family": "example-restore-rehearsal", "role": "arn:made-up", "containers": ["restore"], "purposes": ["rehearsal"]}
        with mock.patch.dict(SETTINGS, programs={**PROGRAMS, "rehearsal": own}):
            self.assertRaisesRegex(approver.Refused, "this is stage", self.account.approve, purpose="rehearsal", environment="rehearsal")
            self.assertRaisesRegex(approver.Refused, "not approved for this purpose", self.account.approve, purpose="rehearsal", environment="stage")
            for purpose in ("practice", "trial"):
                self.assertNotEqual(self.account.ask(self.account.approve(purpose=purpose), purpose="rehearsal")["status"], "ok", purpose)
        self.assertEqual(self.account.assumed, [])

    def test_a_signed_request_is_good_once(self):
        code = self.account.approve()
        asked = []
        first = self.account.ask(code, who=lambda request, *_: asked.append(request) or TASK)
        self.assertEqual(first["status"], "ok")
        self.account.assumed.clear()
        self.account.approve(now=NOW + 1)
        again = handout.answer({"purpose": "trial", "code": code, "caller": asked[0]}, "arn:made-up:function", SETTINGS,
                               self.account, NOW + 1, lambda *_: TASK, self.account.folder, lambda _line: None)
        self.refused(again)

    def test_a_task_that_is_not_as_approved_gets_nothing(self):
        code = self.account.approve()
        task = self.account.tasks[TASK]
        for field, value in [("taskDefinitionArn", DEFINITION[:-1] + "4"), ("launchType", "EC2"), ("lastStatus", "STOPPED"),
                             ("containers", [{"name": "restore", "imageDigest": DIGEST}, {"name": "beside", "imageDigest": DIGEST}]),
                             ("containers", [{"name": "restore", "imageDigest": "sha256:" + "1" * 64}]),
                             ("overrides", {"containerOverrides": [{"name": "restore", "command": ["x"]}]}),
                             ("overrides", {"taskRoleArn": "arn:made-up"}),
                             ("overrides", {"executionRoleArn": "arn:made-up"}),
                             *(("overrides", {one: value}) for one, value in (("cpu", "4096"), ("memory", "8192"), ("ephemeralStorage", {"sizeInGiB": 100}), ("notKnownYet", 0), ("notKnownYet", ""), ("notKnownYet", []), ("cpu", ""),
                                                               ("inferenceAcceleratorOverrides", {}), ("containerOverrides", ""))),
                             *(("overrides", {"containerOverrides": [{"name": "restore", one: ["x"]}]}) for one in ("environment", "environmentFiles", "notKnownYet")),
                             ("overrides", {"containerOverrides": [{"name": "beside"}]}),
                             ("attachments", [{"details": [{"name": "subnetId", "value": "subnet-made-up"}]}]),
                             ("attachments", [{"details": [{"name": "subnetId", "value": "subnet-other"}]}]),
                             ("startedAt", datetime.fromtimestamp(NOW - 5 * 3600, timezone.utc))]:
            was, task[field] = task[field], value
            self.refused(self.account.ask(code))
            task[field] = was
        for groups in (["sg-other"], ["sg-made-up", "sg-more"], []):
            self.account.groups = groups
            self.refused(self.account.ask(code))
        self.account.groups = ["sg-made-up"]
        # none of those tries spent it
        self.assertEqual(self.account.ask(code)["status"], "ok")

    def test_withdrawn_after_the_approval_it_is_refused(self):
        code = self.account.approve()
        self.account.owner({"op": "withdraw", "program": "runner", "definition": DEFINITION, "digest": DIGEST})
        self.refused(self.account.ask(code))

    def test_nothing_is_handed_out_or_written_if_the_message_is_not_taken(self):
        code = self.account.approve()
        self.account.silent = True
        with self.assertRaises(Exception):
            self.account.ask(code)
        self.assertEqual(self.account.assumed, [])
        self.assertEqual(self.account.dynamodb.items["uses"], {})

    def test_practice_does_not_age_or_hold_up_a_real_session(self):
        (self.account.folder / "session-practice.json").write_text((self.account.folder / "session-trial.json").read_text())
        # another task practises: the real one of this restore is not held up
        practised = self.account.approve(task=OTHER, purpose="practice")
        self.assertEqual(self.account.ask(practised, task=OTHER, purpose="practice")["status"], "ok")
        self.assertEqual(self.account.ask(self.account.approve())["status"], "ok")
        # and a task that practised long ago is still too old for a first real session
        fresh = Account()
        fresh.accept()
        (fresh.folder / "session-practice.json").write_text((fresh.folder / "session-trial.json").read_text())
        self.assertEqual(fresh.ask(fresh.approve(purpose="practice"), purpose="practice")["status"], "ok")
        later = NOW + 5 * 3600
        self.assertEqual(fresh.ask(fresh.approve(now=later), now=later)["status"], "refused")
        self.assertIn("too old", fresh.messages[-1])

    def test_two_tasks_of_one_restore_do_not_both_hold_a_session(self):
        first = self.account.approve(task=TASK)
        second = self.account.approve(task=OTHER)
        self.assertEqual(self.account.ask(first, task=TASK)["status"], "ok")
        self.account.assumed.clear()
        self.refused(self.account.ask(second, task=OTHER))
        self.assertIn(TASK, self.account.messages[-1])
        # after the first one's session has ended, a task that is young enough may go on
        later = NOW + 3601
        self.account.tasks[OTHER]["startedAt"] = datetime.fromtimestamp(later - 60, timezone.utc)
        third = self.account.approve(task=OTHER, now=later)
        self.assertEqual(self.account.ask(third, task=OTHER, now=later)["status"], "ok")

    def test_what_the_statement_about_the_rules_allows(self):
        code = self.account.approve()
        for statement in [None, "not json", {**Account.rules("off", None), "key": "arn:another"},
                          {**Account.rules("off", None), "environment": "production"},
                          {**Account.rules("off", None), "written_at": "2027-01-06T00:00:00Z"},
                          {**Account.rules("on", "2027-01-06T00:00:00Z")}, {**Account.rules("off", "2027-01-01T00:00:00Z")}]:
            self.account.statement = statement
            self.refused(self.account.ask(code))
        # rules on since after the program was accepted: what was accepted before doesn't count
        self.account.statement = Account.rules("on", "2027-01-05T11:30:00Z")
        self.refused(self.account.ask(code))
        # and since after the approval was made: there is none that counts
        self.account.statement = Account.rules("on", "2027-01-05T12:00:00Z")
        self.refused(self.account.ask(code), "none")

    def test_practice_takes_the_role_that_opens_made_up_copies_only(self):
        self.account.statement = Account.rules("off", None)
        self.refused(self.account.ask(self.account.approve()))
        code = self.account.approve(purpose="practice")
        (self.account.folder / "session-practice.json").write_text((self.account.folder / "session-trial.json").read_text())
        self.assertEqual(self.account.ask(code, purpose="practice")["status"], "ok")
        self.assertEqual(self.account.assumed[-1]["RoleArn"], SETTINGS["practice_role"])

    def test_while_the_rules_do_not_hold_no_real_copy_is_opened(self):
        code = self.account.approve()
        self.account.change = "goes through"
        self.refused(self.account.ask(code))
        self.assertEqual(self.account.dynamodb.items["uses"], {})

    def test_the_check_cannot_tell_so_nothing_happens(self):
        code = self.account.approve()
        self.account.change = "denied"
        with self.assertRaisesRegex(RuntimeError, "another reason"):
            self.account.ask(code)
        self.assertEqual((self.account.assumed, self.account.dynamodb.items["uses"]), ([], {}))

    def test_a_program_accepted_again_after_the_rules_went_on_counts(self):
        self.account.statement = Account.rules("on", "2027-01-04T00:00:00Z")
        code = self.account.approve()
        self.refused(self.account.ask(code))
        self.account.accept(now=NOW - 25 * 3600, why="the rules are on now")
        self.assertEqual(self.account.ask(code)["status"], "ok")

    def test_no_policy_or_too_long_a_policy_refuses(self):
        code = self.account.approve()
        policy = self.account.folder / "session-trial.json"
        for text in [None, json.dumps({"x": "y" * 2048})]:
            policy.unlink() if text is None else policy.write_text(text)
            self.refused(self.account.ask(code))

    def test_a_spent_and_an_ended_approval_are_told_and_waiting_is_not(self):
        sent = len(self.account.messages)
        self.account.ask("ABCDEFGW")
        self.assertEqual(len(self.account.messages), sent)
        code = self.account.approve()
        self.assertEqual(self.account.ask(code, now=NOW + 900)["status"], "ended")
        self.assertIn("ended", self.account.messages[-1])
        self.account.ask(code)
        self.assertEqual(self.account.ask(code)["status"], "spent")
        self.assertIn("spent", self.account.messages[-1])

    def test_a_refusal_that_cannot_be_told_fails_the_call(self):
        self.account.statement = Account.rules("off", None)
        self.account.silent = True
        with self.assertRaises(Exception):
            self.account.ask("ABCDEFGW")

    def test_another_code_cannot_be_put_to_a_signed_question(self):
        code = self.account.approve()
        asked = {"purpose": "trial", "code": code, "caller": headers("trial", "ABCDEFGW", 1)}
        got = handout.answer(asked, "arn:made-up:function", SETTINGS, self.account, NOW, lambda *_: TASK, self.account.folder,
                             lambda _line: None)
        self.refused(got)
        self.assertEqual(self.account.dynamodb.items["uses"], {}, "and it spends nothing")

    def test_the_request_has_to_be_among_what_was_signed(self):
        code = self.account.approve()
        good = headers("trial", code, 1)
        unsigned = {**good, "authorization": good["authorization"].replace(";" + handout.REQUEST_HEADER, "")}
        for bad in [unsigned, {**good, "host": "elsewhere.example"}, {**good, "x-amz-target": "x"}, {**good, "authorization": "none"},
                    {k: v for k, v in good.items() if k != "x-family-restore-function"},
                    {**good, "x-family-restore-purpose": "restore"}, "not headers"]:
            got = handout.answer({"purpose": "trial", "code": code, "caller": bad}, "arn:made-up:function", SETTINGS, self.account,
                                 NOW, lambda *_: TASK, self.account.folder, lambda _line: None)
            self.refused(got)
        self.assertEqual(self.account.dynamodb.items["uses"], {})

    def test_a_failure_after_the_use_is_written_spends_the_approval(self):
        code = self.account.approve()
        real = self.account.assume_role
        self.account.assume_role = lambda **_: (_ for _ in ()).throw(RuntimeError("AWS is away"))
        with self.assertRaises(RuntimeError):
            self.account.ask(code)
        self.account.assume_role = real
        self.refused(self.account.ask(code), "spent")

    def test_of_two_hand_outs_at_once_one_gets_the_session(self):
        code = self.account.approve()
        real, inner = self.account.publish, []

        def meanwhile(message):
            real(message)
            if "being handed out" in message:
                self.account.publish = real
                inner.append(self.account.ask(code))

        self.account.publish = meanwhile
        outer = self.account.ask(code)
        self.assertEqual((inner[0]["status"], outer["status"]), ("ok", "refused"))
        self.assertEqual(len(self.account.assumed), 1)

    def test_a_definition_that_is_not_the_reviewed_one_is_refused(self):
        code = self.account.approve()
        container = self.account.definition["containerDefinitions"][0]
        for where, field, value in [
                (container, "command", ["other"]), (container, "entryPoint", ["/x"]), (container, "secrets", [{"name": "x"}]),
                (container, "environment", [{"name": "RESTORE_ENVIRONMENT", "value": "staging"}, {"name": "NODE_OPTIONS", "value": "x"}]),
                (container, "mountPoints", [{"sourceVolume": "x"}]), (container, "image", "r.example/keys:latest"),
                (container, "logConfiguration", {"logDriver": "awslogs"}), (container, "newThing", 1),
                (self.account.definition, "volumes", [{"name": "x"}]), (self.account.definition, "executionRoleArn", "arn:made-up"),
                (self.account.definition, "taskRoleArn", "arn:made-up"), (self.account.definition, "newThing", 1),
                (self.account.definition, "containerDefinitions", [container, {**container, "name": "beside"}])]:
            was = where.get(field)
            where[field] = value
            self.refused(self.account.ask(code))
            if was is None:
                del where[field]
            else:
                where[field] = was
        self.assertEqual(self.account.ask(code)["status"], "ok")

    def test_a_trial_waits_a_day_after_an_acceptance_and_one_from_the_future_counts_never(self):
        fresh = Account()
        fresh.accept(now=NOW - 3600)
        self.assertEqual(fresh.ask(fresh.approve())["status"], "refused")
        later = Account()
        later.accept(now=NOW + 3600)
        self.assertEqual(later.ask(later.approve())["status"], "refused")
        self.assertIn("still to come", later.messages[-1])

    def test_a_wrong_code_spends_the_approval_also_if_that_cannot_be_told(self):
        code = self.account.approve()
        other = self.account.approve(task=OTHER)
        self.account.silent = True
        with self.assertRaises(Exception):
            self.account.ask(other)
        self.account.silent = False
        self.refused(self.account.ask(code), "spent")


if __name__ == "__main__":
    unittest.main()
