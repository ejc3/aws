"""The nightly copy's image: only a proved one, only after a good look at the database, and never back. Against stand-ins that keep state.

Run from the repo root:  python3 -S -B modules/family-dump-image/tests/test_image.py"""
import contextlib
import copy
from decimal import Decimal
import importlib.util
import io
import json
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from image import CHECK, Image, NAME, SCHEDULE_FIELDS, TASK_FIELDS  # noqa: E402

ACCOUNT, REGION = "111122223333", "us-west-1"
REPO = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/family-prod/dump"
TASKS = f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{NAME}:"
ONE, TWO, THREE = ("1" * 40, "sha256:" + "a" * 64), ("2" * 40, "sha256:" + "b" * 64), ("3" * 40, "sha256:" + "c" * 64)


class Aws:
    """ECR, ECS, the scheduler and both tables, with what each was asked."""

    def __init__(self):
        self.now, self.calls, self.exit, self.status = 1_000_000, [], 0, "STOPPED"
        self.item, self.proofs, self.images = None, {}, set()
        self.definitions = {TASKS + "1": {
            "family": NAME, "taskDefinitionArn": TASKS + "1", "status": "ACTIVE", "revision": 1, "networkMode": "awsvpc", "cpu": "512", "memory": "1024",
            "taskRoleArn": f"arn:aws:iam::{ACCOUNT}:role/family-prod-dump", "executionRoleArn": f"arn:aws:iam::{ACCOUNT}:role/family-prod-dump-execution",
            "containerDefinitions": [{"name": "dump", "image": f"{REPO}@sha256:{'0' * 64}", "secrets": [{"name": "EXAMPLE", "valueFrom": "example"}]}],
        }}
        self.kept = {
            "Arn": "example", "Name": NAME, "GroupName": NAME, "ScheduleExpression": "cron(30 3 * * ? *)", "ScheduleExpressionTimezone": "America/Los_Angeles",
            "State": "ENABLED", "FlexibleTimeWindow": {"Mode": "OFF"}, "CreationDate": "example", "ResponseMetadata": {},
            "Target": {"Arn": "example-cluster", "RoleArn": "example-starter", "RetryPolicy": {"MaximumRetryAttempts": 0}, "EcsParameters": {
                "TaskDefinitionArn": TASKS + "1", "LaunchType": "FARGATE",
                "NetworkConfiguration": {"awsvpcConfiguration": {"Subnets": ["example-subnet"], "SecurityGroups": ["example-group"], "AssignPublicIp": "ENABLED"}}}}}
        self.lost = None  # the call whose answer gets lost

    def prove(self, which, run):
        commit, digest = which
        self.proofs[f"dump/{commit}"] = {"commit": f"dump/{commit}", "digest": digest, "stage_run_id": str(run)}
        self.proofs[commit] = {"commit": commit, "digest": "sha256:" + "f" * 64, "stage_run_id": str(run)}  # the API's
        self.images.add(digest)

    def did(self, name, **asked):
        self.calls.append((name, copy.deepcopy(asked)))
        if self.lost == name:
            self.lost = None
            raise TimeoutError(name)

    # the two tables
    def get_item(self, Key, ConsistentRead):
        assert ConsistentRead
        found = self.proofs.get(Key["commit"]) if "commit" in Key else self.item
        # numbers come back as DynamoDB gives them
        return {"Item": {k: Decimal(v) if type(v) is int else copy.deepcopy(v) for k, v in found.items()}} if found else {}

    def put_item(self, Item, ConditionExpression, ExpressionAttributeNames, ExpressionAttributeValues=None):
        if ExpressionAttributeValues is None:
            assert ConditionExpression == "attribute_not_exists(#name)"
            fits = self.item is None
        else:
            fits = self.item is not None and self.item["version"] == ExpressionAttributeValues[":read"]
        self.did("save", phase=Item["phase"])
        if not fits:
            raise RuntimeError("ConditionalCheckFailedException")
        self.item = copy.deepcopy(Item)

    def batch_get_image(self, repositoryName, imageIds):
        assert repositoryName == "family-prod/dump"
        digest = imageIds[0]["imageDigest"]
        return {"images": [{"imageId": {"imageDigest": digest}}]} if digest in self.images else {"failures": ["example"]}

    def describe_task_definition(self, taskDefinition):
        assert taskDefinition == NAME  # by its family: the newest one
        return {"taskDefinition": copy.deepcopy(self.definitions[f"{TASKS}{len(self.definitions)}"])}

    def register_task_definition(self, tags, **config):
        assert set(config) <= TASK_FIELDS
        arn = f"{TASKS}{len(self.definitions) + 1}"
        self.definitions[arn] = {**copy.deepcopy(config), "taskDefinitionArn": arn, "status": "ACTIVE"}
        self.did("register", tags=tags, **config)
        return {"taskDefinition": {"taskDefinitionArn": arn}}

    def run_task(self, **asked):
        self.did("run", **asked)
        return {"tasks": [{"taskArn": "task/" + asked["clientToken"]}]}

    def describe_tasks(self, cluster, tasks):
        if self.status is None:
            return {"tasks": [], "failures": [{"reason": "MISSING"}]}
        ended = {"containers": [{"name": "dump", "exitCode": self.exit}]} if self.exit is not None else {"containers": [{"name": "dump"}]}
        return {"tasks": [{"taskArn": tasks[0], "lastStatus": self.status, **ended}]}

    def get_schedule(self, GroupName, Name):
        assert (GroupName, Name) == (NAME, NAME)
        return copy.deepcopy(self.kept)

    def update_schedule(self, **schedule):
        assert set(schedule) <= SCHEDULE_FIELDS
        self.kept = {**schedule, "Arn": "example", "CreationDate": "example", "ResponseMetadata": {}}
        self.did("update", **schedule)

    @property
    def task(self):
        return self.kept["Target"]["EcsParameters"]["TaskDefinitionArn"]

    def named(self, name):
        return [asked for called, asked in self.calls if called == name]


class Tests(unittest.TestCase):
    def setUp(self):
        self.aws = Aws()
        for n, which in enumerate((ONE, TWO, THREE), 1):
            self.aws.prove(which, 100 * n)
        self.image = Image(*[self.aws] * 5, ACCOUNT, REGION, clock=lambda: self.aws.now)

    def start(self, which, run):
        return self.image.dispatch({"action": "start", "commit": which[0], "digest": which[1], "run_number": run})["answer"]

    def finish(self, run):
        return self.image.dispatch({"action": "finish", "run_number": run})["answer"]

    def checks(self):
        return [ran for ran in self.aws.named("run") if "overrides" in ran]

    def copies(self):
        return [ran for ran in self.aws.named("run") if "overrides" not in ran]

    def test_a_copy_is_made_at_once_after_a_new_image_and_one_a_day_at_most(self):
        self.start(ONE, 1)
        self.assertEqual(self.copies(), [])
        done = {"action": "finish", "run_number": 1}
        self.assertEqual(self.image.dispatch(done)["copy"], "started")
        copy_, = self.copies()
        self.assertEqual((copy_["taskDefinition"], copy_["cluster"], copy_["enableExecuteCommand"]), (self.aws.task, "family-prod", False))
        self.assertEqual({k: v for k, v in copy_.items() if k != "clientToken"}, {k: v for k, v in self.checks()[0].items() if k not in ("clientToken", "overrides")})
        self.assertEqual(self.image.dispatch(done)["copy"], "started")
        self.assertEqual(len(self.copies()), 1)
        self.aws.now += 3600
        self.start(TWO, 2)
        self.assertEqual(self.image.dispatch({**done, "run_number": 2})["copy"], "one was started today already")
        self.aws.now += 86400
        self.start(THREE, 3)
        self.assertEqual(self.image.dispatch({**done, "run_number": 3})["copy"], "started")
        self.assertEqual(len(self.copies()), 2)

    def test_a_copy_that_doesn_t_start_takes_nothing_from_the_image(self):
        self.start(ONE, 1)
        self.aws.lost = "run"
        done = {"action": "finish", "run_number": 1}
        self.assertEqual(self.image.dispatch(done), {"answer": "set", "commit": ONE[0], "copy": "not started"})
        self.assertEqual((self.image.dispatch(done)["copy"], self.aws.task), ("not started", TASKS + "2"))
        # it may have started all the same, so it counts
        self.start(TWO, 2)
        self.assertEqual(self.image.dispatch({**done, "run_number": 2})["copy"], "one was started today already")

    def test_wherever_an_answer_is_lost_asking_again_goes_on(self):
        for phase in ("passed", "copying", "set"):
            with self.subTest(phase):
                self.setUp()
                self.start(ONE, 1)
                real, lost = self.aws.put_item, []

                def put_item(Item, **more):
                    if Item["phase"] == phase and not lost:
                        lost.append(phase)
                        raise TimeoutError(phase)  # and it was not written
                    real(Item=Item, **more)

                self.aws.put_item = put_item
                with self.assertRaises(TimeoutError):
                    self.finish(1)
                self.assertEqual(self.image.dispatch({"action": "finish", "run_number": 1}), {"answer": "set", "commit": ONE[0], "copy": "started"})
                self.assertEqual(self.aws.task, TASKS + "2")
                self.assertEqual(len({ran["clientToken"] for ran in self.copies()}), 1)  # ECS starts one task for one token
                self.assertEqual(int(self.aws.item["accepted_stage_run"]), 100)

    def test_ecs_may_forget_the_check_once_it_has_passed(self):
        self.start(ONE, 1)
        self.aws.lost = "update"
        with self.assertRaises(TimeoutError):
            self.finish(1)
        self.aws.status, self.aws.now = None, self.aws.now + 90_000
        self.assertEqual((self.finish(1), self.aws.task), ("set", TASKS + "2"))

    def test_two_at_once_do_not_both_write(self):
        self.start(ONE, 1)
        read = self.aws.get_item(Key={"name": NAME}, ConsistentRead=True)["Item"]
        self.finish(1)
        with self.assertRaisesRegex(RuntimeError, "Conditional"):
            self.image.finish(read)
        self.assertEqual(len(self.copies()), 1)

    def test_while_the_schedule_is_off_nothing_connects_to_the_database(self):
        self.aws.kept["State"] = "DISABLED"
        off = {"answer": "off", "why": "the schedule is off"}
        event = {"action": "start", "commit": ONE[0], "digest": ONE[1], "run_number": 1}
        self.assertEqual((self.image.dispatch(event), self.aws.calls), (off, []))
        self.aws.kept["State"] = "ENABLED"  # it was only off for a while: the same run may ask again
        self.assertEqual((self.start(ONE, 1), self.finish(1)), ("checking", "set"))

    def test_turned_off_between_the_start_and_the_end_it_gets_its_image_and_makes_no_copy(self):
        self.start(ONE, 1)
        self.aws.kept["State"] = "DISABLED"
        self.assertEqual(self.image.dispatch({"action": "finish", "run_number": 1}), {"answer": "set", "commit": ONE[0], "copy": "the schedule is off"})
        self.assertEqual((self.copies(), self.aws.kept["State"], self.aws.task), ([], "DISABLED", TASKS + "2"))

    def test_an_older_release_built_again_late_is_still_older(self):
        self.start(TWO, 1)
        self.finish(1)
        self.aws.proofs[f"dump/{ONE[0]}"]["stage_run_id"] = "900"  # its image alone: the API's run was 100
        self.assertEqual((self.start(ONE, 2), self.aws.task), ("kept", TASKS + "2"))
        self.assertEqual((self.start(THREE, 3), self.finish(3)), ("checking", "set"))

    def stray(self, to=TASKS + "1"):
        self.aws.kept["Target"]["EcsParameters"]["TaskDefinitionArn"] = to

    def look(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            answer = self.image.dispatch({"action": "look"})["answer"]
        said = json.loads(out.getvalue())
        self.assertEqual((said["ScheduleStrayed"], said["Schedule"]), (int(answer == "strayed"), NAME))
        return answer

    def test_a_schedule_that_was_given_another_task_gets_the_right_one_back(self):
        # the stack made the schedule anew, with the first image
        self.start(THREE, 1)
        self.finish(1)
        for which, run in ((THREE, 1), (TWO, 2), (TWO, 2), (THREE, 3)):  # the same run again, an older release, that one again, the same release in a new run
            with self.subTest(run=run):
                self.stray()
                self.assertEqual(self.look(), "strayed")
                checks = len(self.checks())
                self.assertEqual(self.start(which, run), "checking")
                self.assertEqual(self.start(which, run), "checking")  # an answer that was lost
                self.assertEqual((len(self.checks()), self.aws.task), (checks + 1, TASKS + "1"))  # looked at first
                said = self.image.dispatch({"action": "finish", "run_number": run})
                self.assertEqual((said["answer"], said["commit"]), ("set", THREE[0]))
                self.assertEqual(self.aws.definitions[self.aws.task]["containerDefinitions"][0]["image"], f"{REPO}@{THREE[1]}")
                self.assertEqual(self.look(), "fine")
        self.assertEqual(self.start(TWO, 4), "kept")

    def test_a_right_one_that_can_no_longer_copy_isn_t_put_back(self):
        self.start(THREE, 1)
        self.finish(1)
        self.stray()
        self.aws.exit = 1
        self.assertEqual((self.start(TWO, 2), self.finish(2), self.aws.task, self.look()), ("checking", "failed", TASKS + "1", "strayed"))

    def test_a_setting_that_the_stack_changed_is_noticed_and_taken_over(self):
        self.start(THREE, 1)
        self.finish(1)
        self.assertEqual(self.look(), "fine")
        changed = {**copy.deepcopy(self.aws.definitions[TASKS + "1"]), "taskDefinitionArn": TASKS + "3", "memory": "2048"}  # with the stack's own first image
        self.aws.definitions[TASKS + "3"] = changed
        self.assertEqual(self.look(), "strayed")
        self.assertEqual((self.start(TWO, 2), self.finish(2), self.look()), ("checking", "set", "fine"))
        now = self.aws.definitions[self.aws.task]
        self.assertEqual((now["memory"], now["containerDefinitions"][0]["image"]), ("2048", f"{REPO}@{THREE[1]}"))

    def test_what_was_made_here_and_failed_is_no_change_of_the_stack_s(self):
        self.start(ONE, 1)
        self.finish(1)
        self.aws.exit = 1
        self.assertEqual((self.start(TWO, 2), self.finish(2), self.look()), ("checking", "failed", "fine"))

    def test_a_failed_check_hides_no_change_of_the_stack_s(self):
        self.start(ONE, 1)
        self.finish(1)
        self.aws.definitions[TASKS + "3"] = {**copy.deepcopy(self.aws.definitions[TASKS + "1"]), "taskDefinitionArn": TASKS + "3", "memory": "2048"}
        self.aws.exit = 1
        for which, run in ((TWO, 2), (TWO, 3), (ONE, 4)):  # each registers one of its own over the stack's, or takes the last one
            self.assertEqual((self.start(which, run), self.finish(run), self.look()), ("checking", "failed", "strayed"))
        self.aws.exit = 0
        self.assertEqual((self.start(ONE, 5), self.finish(5), self.look()), ("checking", "set", "fine"))
        self.assertEqual(self.aws.definitions[self.aws.task]["memory"], "2048")
        self.aws.exit = 1  # and from here on it is no news any more
        self.assertEqual((self.start(TWO, 6), self.finish(6), self.look()), ("checking", "failed", "fine"))

    def test_an_image_whose_giving_was_not_noted_still_counts_as_the_newest(self):
        def interrupted(how):
            """TWO is in the schedule, and the journal still says ONE."""
            self.setUp()
            self.start(ONE, 1)
            self.finish(1)
            self.start(TWO, 2)
            real = self.aws.put_item

            def put_item(Item, **more):
                if Item["phase"] in ("copying", "set"):
                    raise TimeoutError("not written")
                real(Item=Item, **more)

            if how == "the answer":
                self.aws.lost = "update"
            else:
                self.aws.put_item = put_item
            with self.assertRaises(TimeoutError):
                self.finish(2)
            self.aws.put_item = real
            self.assertEqual((self.aws.item["phase"], self.aws.task, self.aws.item["given"]["commit"]), ("passed", TASKS + "3", ONE[0]))

        for how in ("the answer", "the note"):
            with self.subTest(how):
                interrupted(how)
                self.assertEqual((self.start(ONE, 3), self.aws.task, self.look()), ("kept", TASKS + "3", "fine"))
                self.assertEqual((int(self.aws.item["accepted_stage_run"]), self.aws.item["given"]["commit"]), (200, TWO[0]))
                self.stray()  # it is noted for good: also if the schedule is made anew after that, the newer one comes back
                self.assertEqual((self.start(ONE, 4), self.finish(4)), ("checking", "set"))
                self.assertEqual(self.aws.definitions[self.aws.task]["containerDefinitions"][0]["image"], f"{REPO}@{TWO[1]}")
                interrupted(how)
                self.assertEqual((self.start(THREE, 3), self.finish(3), self.look()), ("checking", "set", "fine"))  # a newer one goes on as ever
                self.assertEqual(int(self.aws.item["accepted_stage_run"]), 300)

    def test_an_old_run_says_that_it_can_t_put_it_right(self):
        self.start(ONE, 1)
        self.finish(1)
        self.start(TWO, 5)
        self.finish(5)
        self.assertEqual(self.start(ONE, 1), "kept")
        self.stray()
        with self.assertRaisesRegex(ValueError, "Start a new run"):
            self.start(ONE, 1)
        self.assertEqual((self.start(TWO, 6), self.finish(6)), ("checking", "set"))

    def test_before_the_first_it_needs_no_schedule(self):
        def none(**_):
            raise LookupError("ResourceNotFoundException")

        self.aws.get_schedule = none
        self.assertEqual(self.look(), "fine")

    def test_nothing_has_strayed_before_the_first_and_while_one_is_given(self):
        self.assertEqual(self.look(), "fine")
        self.start(ONE, 1)
        self.assertEqual(self.look(), "fine")
        real = self.aws.put_item

        def put_item(Item, **more):
            if Item["phase"] == "copying":
                raise TimeoutError("not written")
            real(Item=Item, **more)

        self.finish(1)
        self.start(TWO, 2)
        self.aws.now += 90_000
        self.aws.put_item = put_item
        with self.assertRaises(TimeoutError):
            self.finish(2)
        self.assertEqual((self.look(), self.aws.task), ("fine", TASKS + "3"))

    def test_the_alarm_reaches_the_owner_in_words(self):
        here = Path(__file__).resolve().parents[1]
        name, = re.findall(r'alarm_name\s*= "([^"]+)"', (here / "main.tf").read_text())
        found = importlib.util.spec_from_file_location("delivery", here.parent / "family-alerts/delivery.py")
        delivery = importlib.util.module_from_spec(found)
        found.loader.exec_module(delivery)
        self.assertIn("dump", delivery.CATEGORIES[name])

    def test_a_look_changes_nothing(self):
        self.start(ONE, 1)
        self.finish(1)
        self.stray()
        before = (len(self.aws.calls), copy.deepcopy(self.aws.item))
        self.look()
        self.assertEqual((len(self.aws.calls), self.aws.item), before)
        with self.assertRaises(ValueError):
            self.image.dispatch({"action": "look", "run_number": 1})

    def test_without_the_api_s_proof_there_is_none(self):
        del self.aws.proofs[ONE[0]]
        with self.assertRaisesRegex(ValueError, "proved"):
            self.start(ONE, 1)

    def test_a_setting_that_it_would_lose_stops_it(self):
        self.aws.definitions[TASKS + "1"].update(enableFaultInjection=False, inferenceAccelerators=[])  # said, and nothing set
        self.assertEqual(self.start(ONE, 1), "checking")
        self.aws.definitions[TASKS + "2"]["pidMode"] = "task"
        with self.assertRaisesRegex(ValueError, "pidMode"):
            self.start(TWO, 2)
        self.aws.kept["Example"] = "x"
        with self.assertRaisesRegex(ValueError, "Example"):
            self.finish(1)

    def test_after_a_failed_check_there_is_no_copy(self):
        self.aws.exit = 1
        self.start(ONE, 1)
        self.finish(1)
        self.assertEqual(self.copies(), [])

    def test_the_schedule_gets_the_image_only_after_a_good_check_and_keeps_all_else(self):
        before = self.aws.get_schedule(NAME, NAME)
        self.aws.status = "RUNNING"
        self.assertEqual(self.start(ONE, 1), "checking")
        self.assertEqual((self.finish(1), self.aws.task), ("checking", TASKS + "1"))
        self.aws.status = "STOPPED"
        self.assertEqual((self.finish(1), self.aws.task), ("set", TASKS + "2"))
        after = self.aws.get_schedule(NAME, NAME)
        after["Target"]["EcsParameters"]["TaskDefinitionArn"] = TASKS + "1"
        self.assertEqual(after, before)
        old, new = self.aws.definitions[TASKS + "1"], self.aws.definitions[TASKS + "2"]
        self.assertEqual(new["containerDefinitions"][0], {**old["containerDefinitions"][0], "image": f"{REPO}@{ONE[1]}"})
        self.assertEqual({k: v for k, v in new.items() if k not in ("containerDefinitions", "taskDefinitionArn")},
                         {k: v for k, v in old.items() if k not in ("containerDefinitions", "taskDefinitionArn", "revision")})
        self.assertEqual(self.finish(1), "set")  # asked again, nothing more happens
        self.assertEqual(len(self.aws.named("update")), 1)

    def test_the_check_is_the_program_s_own_look_once_and_nothing_else(self):
        self.start(ONE, 1)
        ran, = self.aws.named("run")
        self.assertEqual(ran["overrides"], {"containerOverrides": [{"name": "dump", "command": ["node", "apps/family/server/src/dump.ts", "check"]}]})
        self.assertEqual((ran["cluster"], ran["taskDefinition"], ran["count"], ran["enableExecuteCommand"]), ("family-prod", TASKS + "2", 1, False))
        self.assertEqual(ran["networkConfiguration"], {"awsvpcConfiguration": {"subnets": ["example-subnet"], "securityGroups": ["example-group"], "assignPublicIp": "ENABLED"}})
        self.assertEqual(CHECK[-1], "check")

    def test_any_other_end_leaves_the_schedule_as_it_is_and_the_next_release_tries_again(self):
        for n, code in enumerate((1, 2, 137, None), 1):  # None: the container never began
            self.aws.exit = code
            self.start(ONE, n)
            self.assertEqual((self.finish(n), self.aws.task), ("failed", TASKS + "1"), code)
            self.assertEqual(self.finish(n), "failed")
        self.aws.exit = 0
        self.start(TWO, 9)
        self.assertEqual(self.finish(9), "set")
        self.assertEqual(self.aws.definitions[self.aws.task]["containerDefinitions"][0]["image"], f"{REPO}@{TWO[1]}")

    def test_a_task_that_ecs_doesn_t_know_yet_is_waited_for_and_one_it_has_forgotten_is_no_pass(self):
        self.start(ONE, 1)
        self.aws.status = None
        self.assertEqual(self.finish(1), "checking")
        self.aws.now += 601
        self.assertEqual((self.finish(1), self.aws.task), ("failed", TASKS + "1"))

    def test_it_never_goes_back(self):
        self.start(TWO, 5)
        self.finish(5)
        kept = self.aws.task
        self.assertEqual(self.start(ONE, 4), "kept")  # an older run that comes late
        self.assertEqual(self.start(ONE, 6), "kept")  # a newer run with an older release: production went back
        self.assertEqual((self.finish(4), self.aws.task), ("kept", kept))
        self.assertEqual(len(self.checks()), 1)
        self.start(THREE, 7)
        self.assertEqual(self.finish(7), "set")
        # a check that failed doesn't count as newer: what was in use before it still is
        self.aws.exit = 1
        self.aws.prove(("4" * 40, "sha256:" + "d" * 64), 400)
        self.start(("4" * 40, "sha256:" + "d" * 64), 8)
        self.finish(8)
        self.aws.exit = 0
        self.assertEqual(self.start(THREE, 9), "checking")
        self.assertEqual(self.finish(9), "set")

    def test_a_setting_that_the_stack_changed_comes_along_also_with_the_same_image(self):
        self.start(ONE, 1)
        self.finish(1)
        changed = copy.deepcopy(self.aws.definitions[TASKS + "2"])
        changed["taskDefinitionArn"], changed["memory"] = TASKS + "3", "2048"
        changed["containerDefinitions"][0]["image"] = f"{REPO}@sha256:{'0' * 64}"  # the stack's own, older one
        self.aws.definitions[TASKS + "3"] = changed
        self.assertEqual((self.start(ONE, 2), self.finish(2)), ("checking", "set"))
        now = self.aws.definitions[self.aws.task]
        self.assertEqual((now["memory"], now["containerDefinitions"][0]["image"]), ("2048", f"{REPO}@{ONE[1]}"))

    def test_a_newer_run_takes_over_from_one_that_never_ended(self):
        self.aws.status = "RUNNING"
        self.start(ONE, 1)
        self.start(TWO, 2)
        self.aws.status = "STOPPED"
        self.assertEqual(self.finish(1), "kept")
        self.assertEqual(self.finish(2), "set")
        self.assertEqual(self.aws.definitions[self.aws.task]["containerDefinitions"][0]["image"], f"{REPO}@{TWO[1]}")

    def test_only_a_proved_image_that_is_in_production_s_repository(self):
        four = ("4" * 40, "sha256:" + "d" * 64)
        with self.assertRaisesRegex(ValueError, "proved"):
            self.start(four, 1)
        with self.assertRaisesRegex(ValueError, "proved"):
            self.start((ONE[0], TWO[1]), 1)
        # the API's own mark, for the same commit, proves nothing about the copy's image
        self.aws.proofs = {ONE[0]: {"commit": ONE[0], "digest": ONE[1], "stage_run_id": "100"}}
        with self.assertRaisesRegex(ValueError, "proved"):
            self.start(ONE, 1)
        self.aws.prove(ONE, 100)
        self.aws.images.clear()
        with self.assertRaisesRegex(ValueError, "repository"):
            self.start(ONE, 1)
        self.assertEqual((self.aws.calls, self.aws.item), ([], None))

    def test_an_answer_that_got_lost_is_asked_for_again_with_the_same_run(self):
        self.aws.lost = "run"
        with self.assertRaises(TimeoutError):
            self.start(ONE, 1)
        with self.assertRaisesRegex(ValueError, "Ask for the start again"):
            self.finish(1)
        self.assertEqual(self.start(ONE, 1), "checking")
        first, second = self.aws.named("run")
        self.assertEqual(first, second)  # the same token: ECS starts one task
        self.assertLessEqual(len(first["clientToken"]), 64)
        self.aws.lost = "update"
        with self.assertRaises(TimeoutError):
            self.finish(1)
        self.assertEqual((self.finish(1), self.aws.task), ("set", TASKS + "2"))
        with self.assertRaisesRegex(ValueError, "same run"):
            self.start(TWO, 1)

    def test_a_task_that_somebody_changed_is_not_carried_on(self):
        first = self.aws.definitions[TASKS + "1"]
        for change in ({"taskRoleArn": "example"}, {"executionRoleArn": "example"}, {"status": "INACTIVE"}, {"family": "family-prod"},
                       {"containerDefinitions": first["containerDefinitions"] * 2}, {"containerDefinitions": [{"name": "dump", "image": f"{REPO}:latest"}]},
                       {"containerDefinitions": [{"name": "dump", "image": f"example.com/dump@{ONE[1]}"}]}):
            self.aws.definitions[TASKS + "1"] = {**first, **change}
            with self.assertRaises(ValueError, msg=str(change)[:40]):
                self.start(ONE, 1)
        self.aws.definitions[TASKS + "1"] = first
        self.start(ONE, 1)
        self.aws.kept["Target"]["EcsParameters"]["TaskDefinitionArn"] = TASKS + "77"
        with self.assertRaisesRegex(ValueError, "meanwhile"):
            self.finish(1)
        self.aws.kept["Target"]["EcsParameters"]["TaskDefinitionArn"] = f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/family-prod:7"
        with self.assertRaisesRegex(ValueError, "own task"):
            self.start(ONE, 2)

    def test_an_event_is_exactly_as_agreed(self):
        good = {"action": "start", "commit": ONE[0], "digest": ONE[1], "run_number": 1}
        for bad in (None, {}, {"action": "status"}, {**good, "more": 1}, {**good, "commit": "1"}, {**good, "digest": ONE[1] + "\n"}, {**good, "run_number": "1"},
                    {**good, "run_number": True}, {**good, "run_number": 0}, {"action": "finish"}, {"action": "finish", "run_number": 1, "commit": ONE[0]}):
            with self.assertRaises(ValueError, msg=bad):
                self.image.dispatch(bad)
        with self.assertRaisesRegex(ValueError, "started nothing"):
            self.finish(1)


if __name__ == "__main__":
    unittest.main(buffer=True)
