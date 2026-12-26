#!/usr/bin/env python3
"""Family staging's releases by exact image (family-stage-api/pinned.py), against a stand-in for ECS that goes back by itself."""
import copy
import datetime
import decimal
import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "family-stage-api"))
import pinned  # noqa: E402
import release as module  # noqa: E402

REPO = "example.dkr.ecr.us-west-1.amazonaws.com/family/api"
TD = "arn:aws:ecs:us-west-1:000000000000:task-definition/family:"
PARAMETER = "/family/stage-settings"
A, B, C, D = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
IMAGE = {c: "sha256:" + c[0] * 64 for c in (A, B, C, D)}


class NotThere(Exception):
    pass


def stored(value):
    """What the journal gives back for what was put into it: boto3's table turns every number into a Decimal."""
    if isinstance(value, dict):
        return {k: stored(v) for k, v in value.items()}
    if isinstance(value, list):
        return [stored(v) for v in value]
    return decimal.Decimal(value) if type(value) is int else value


class Stage:
    """ECS, ECR, the journal and Terraform's parameter, as far as the function uses them."""

    class exceptions:
        ParameterNotFound = NotThere

    def __init__(self):
        self.now, self.count, self.definitions, self.items, self.parameter = 1000.5, 0, {}, {}, None
        self.gone = set()      # digests no longer in the repository
        self.updates = []      # what ECS was asked to start
        self.lose = None       # None, "request" or "answer"
        self.stale = 0         # describe_services answers from before the last change, this many times
        self.no_tags = False   # whether reading a definition's tags is refused
        self.running = None    # the digest a task's moving tag was resolved to
        self.deployment = self.before = None

    # --- set-up and what ECS does by itself
    def terraform(self, commit, setting, image=None, status="ACTIVE"):
        """Terraform registers a definition and says so in its parameter."""
        arn = self.add({"family": "family", "cpu": "512", "taskRoleArn": "task", "containerDefinitions": [
            {"name": "api", "image": image or f"{REPO}@{IMAGE[commit]}", "environment": [{"name": "SETTING", "value": setting}]},
            {"name": "zero-cache", "image": "zero@sha256:" + "0" * 64}]}, [])
        self.parameter = arn
        return arn

    def add(self, config, tags):
        self.count += 1
        arn = TD + str(self.count)
        self.definitions[arn] = {"taskDefinition": {**copy.deepcopy(config), "taskDefinitionArn": arn, "status": "ACTIVE",
                                                    "revision": self.count, "registeredBy": "someone"}, "tags": tags}
        return arn

    def deploy(self, arn, state="IN_PROGRESS"):
        self.before = self.deployment
        number = int(self.deployment["id"].split("/")[1]) + 1 if self.deployment else 100
        self.deployment = {"id": f"ecs-svc/{number}", "status": "PRIMARY", "taskDefinition": arn, "rolloutState": state}

    def came_up(self):
        self.deployment["rolloutState"] = "COMPLETED"
        self.good = self.deployment["taskDefinition"]

    def failed_and_went_back(self):
        self.deploy(self.good, "COMPLETED")

    # --- the calls
    def describe_services(self, cluster, services):
        assert (cluster, services) == ("family", ["family"])
        shown = self.deployment
        if self.stale:
            self.stale -= 1
            shown = self.before
        return {"services": [{"status": "ACTIVE", "desiredCount": 1, "taskDefinition": shown["taskDefinition"],
                              "deployments": [copy.deepcopy(shown), {"id": "old", "status": "ACTIVE"}]}]}

    def describe_task_definition(self, taskDefinition, include):
        found = copy.deepcopy(self.definitions[taskDefinition])
        if include != ["TAGS"]:
            assert include == []
            del found["tags"]
        elif self.no_tags:
            raise PermissionError("ecs:ListTagsForResource")
        return found

    def register_task_definition(self, tags, **config):
        assert not {"status", "revision", "registeredBy", "taskDefinitionArn"} & config.keys()
        return {"taskDefinition": {"taskDefinitionArn": self.add(config, tags)}}

    def update_service(self, **args):
        assert args.keys() == {"cluster", "service", "taskDefinition"}, args
        assert (args["cluster"], args["service"]) == ("family", "family")
        change = self.items["family"]["change"]
        assert change["target"] == args["taskDefinition"] and change["baseline"] == self.deployment["id"], "not journaled first"
        self.updates.append(args["taskDefinition"])
        lose, self.lose = self.lose, None
        if lose == "request":
            raise TimeoutError("ECS never got it")
        self.deploy(args["taskDefinition"])
        if lose == "answer":
            raise TimeoutError("ECS did it, the answer got lost")
        return {"service": {"deployments": [copy.deepcopy(self.deployment)]}}

    def list_tasks(self, cluster, serviceName, desiredStatus):
        assert (cluster, serviceName, desiredStatus) == ("family", "family", "RUNNING")
        return {"taskArns": ["task/1"] if self.running else []}

    def describe_tasks(self, cluster, tasks):
        return {"tasks": [{"taskDefinitionArn": self.deployment["taskDefinition"], "lastStatus": "RUNNING", "containers": [
            {"name": "zero-cache", "imageDigest": "sha256:" + "0" * 64}, {"name": "api", "imageDigest": self.running}]}]}

    def batch_get_image(self, repositoryName, imageIds):
        assert repositoryName == "family/api"
        [wanted] = imageIds
        digest = wanted.get("imageDigest") or IMAGE.get(wanted["imageTag"])
        if digest not in IMAGE.values() or digest in self.gone:
            return {"images": [], "failures": [{"failureCode": "ImageNotFound"}]}
        # One digest can carry several tags, and then comes back once for each.
        return {"images": [{"imageId": {"imageDigest": digest}}] * (2 if "imageDigest" in wanted else 1)}

    def get_parameter(self, Name):
        assert Name == PARAMETER
        if not self.parameter:
            raise NotThere()
        return {"Parameter": {"Value": self.parameter, "LastModifiedDate": datetime.datetime(2026, 1, 2, 3, 4, 5, 6)}}

    def get_item(self, Key, ConsistentRead):
        assert ConsistentRead
        found = self.items.get(Key["stage"])
        return {"Item": stored(found)} if found else {}

    def put_item(self, Item):
        self.items[Item["stage"]] = copy.deepcopy(Item)

    def sleep(self, seconds):
        self.now += seconds


class Case(unittest.TestCase):
    def setUp(self):
        self.stage = Stage()
        self.api = pinned.Pinned(self.stage, self.stage, self.stage, self.stage, REPO, PARAMETER,
                                 now=lambda: self.stage.now, sleep=self.stage.sleep)
        self.run_number = 10

    def pin(self, commit=A):
        """Staging as it is once the change to a digest is over: Terraform's definition runs, with this image."""
        self.stage.deploy(self.stage.terraform(commit, "one"))
        self.stage.came_up()
        return self.stage.deployment["taskDefinition"]

    def event(self, commit, run=None):
        self.run_number = run or self.run_number + 1
        return {"commit": commit, "digest": IMAGE[commit], "run_number": self.run_number}

    def ship(self, commit, up=True):
        answer = self.api.release(self.event(commit))
        if up is not None:
            self.stage.came_up() if up else self.stage.failed_and_went_back()
        return answer

    def back(self):
        return self.api.back({"action": "back", "from": self.live()})

    def live(self):
        return self.stage.deployment["taskDefinition"]

    def config(self, arn=None):
        return self.stage.definitions[arn or self.live()]["taskDefinition"]

    def prove(self, older, newer, passed=True):
        self.stage.put_item({**pinned.proof_key(older, newer), "passed": passed})


class Release(Case):
    def test_it_copies_what_came_up_and_changes_only_the_api_image(self):
        first = self.pin()
        event = self.event(B)
        self.assertEqual(self.api.release(event), {**event, "deployment_id": "ecs-svc/101"})
        before, after = self.config(first), self.config()
        self.assertEqual(after["containerDefinitions"][0].pop("image"), f"{REPO}@{IMAGE[B]}")
        before["containerDefinitions"][0].pop("image")
        for config in (before, after):
            for own in ("taskDefinitionArn", "revision"):
                config.pop(own)
        self.assertEqual(after, before)
        self.assertEqual({t["key"]: t["value"] for t in self.stage.definitions[self.live()]["tags"]},
                         {"ReleaseBroker": "family-stage-api-release", "FamilyCommit": B, "SettingsFrom": first})

    def test_settings_come_from_the_same_terraform_definition_through_many_releases(self):
        first = self.pin()
        for commit in (B, C, D):
            self.ship(commit)
        self.assertEqual({t["key"]: t["value"] for t in self.stage.definitions[self.live()]["tags"]}["SettingsFrom"], first)

    def test_a_wrong_digest_or_an_unknown_commit_starts_nothing(self):
        self.pin()
        with self.assertRaisesRegex(ValueError, "immutable commit tag"):
            self.api.release({**self.event(B), "digest": IMAGE[C]})
        with self.assertRaisesRegex(ValueError, "exactly one"):
            self.api.release({"commit": "e" * 40, "digest": IMAGE[B], "run_number": 30})
        self.assertEqual((self.stage.updates, self.stage.items), ([], {}))

    def test_an_older_run_and_the_same_run_with_another_image_are_refused(self):
        self.pin()
        self.ship(B)
        with self.assertRaisesRegex(ValueError, "newer workflow run"):
            self.api.release({**self.event(C), "run_number": 10})
        with self.assertRaisesRegex(ValueError, "cannot change its image"):
            self.api.release({**self.event(C), "run_number": 11})
        self.assertEqual(len(self.stage.updates), 1)

    def test_the_same_run_twice_starts_once_and_never_undoes_what_came_after(self):
        self.pin()
        self.ship(B)
        event = self.event(C)
        first = self.api.release(event)
        self.assertEqual(self.api.release(event), first)
        self.stage.came_up()
        self.prove(B, C)
        self.back()
        self.stage.came_up()
        self.assertEqual(self.api.release(event), first)
        self.assertEqual(self.config()["containerDefinitions"][0]["image"], f"{REPO}@{IMAGE[B]}")

    def test_another_run_for_the_image_that_is_live_or_on_its_way_starts_nothing(self):
        self.pin()
        first = self.ship(B, up=None)
        self.assertEqual(self.api.release(self.event(B))["deployment_id"], first["deployment_id"])
        self.stage.came_up()
        self.assertEqual(self.api.release(self.event(B))["deployment_id"], first["deployment_id"])
        self.assertEqual(len(self.stage.updates), 1)

    def test_a_request_ecs_never_got_is_sent_again_only_after_the_waiting_time(self):
        self.pin()
        self.stage.lose = "request"
        event = self.event(B)
        with self.assertRaises(TimeoutError):
            self.api.release(event)
        with self.assertRaisesRegex(RuntimeError, "uncertain"):
            self.api.release(event)
        self.assertEqual(len(self.stage.updates), 1)
        self.stage.now += 300
        self.assertEqual(self.api.release(event)["deployment_id"], "ecs-svc/101")
        self.assertEqual(self.stage.updates, [self.live()] * 2)  # the same definition, not a second copy
        self.assertEqual(self.stage.count, 2)

    def test_a_lost_answer_is_found_again_also_while_ecs_still_shows_the_old_one(self):
        self.pin()
        self.stage.lose, event = "answer", self.event(B)
        with self.assertRaises(TimeoutError):
            self.api.release(event)
        self.stage.stale = 3
        self.assertEqual(self.api.release(event)["deployment_id"], "ecs-svc/101")
        self.assertEqual(len(self.stage.updates), 1)

    def test_a_release_during_a_failing_one_copies_the_last_that_came_up(self):
        self.pin()
        self.ship(B)
        good = self.live()
        # By hand, as in the test of a failing release: a definition that can't start.
        broken = copy.deepcopy(self.config(good))
        broken["containerDefinitions"][0]["command"] = ["false"]
        for own in ("taskDefinitionArn", "revision", "status", "registeredBy"):
            broken.pop(own)
        self.api.table.put_item(self.api.observe(self.api.read(), self.stage.deployment))
        self.stage.deploy(self.stage.add(broken, []))
        self.ship(C)
        self.assertNotIn("command", self.config()["containerDefinitions"][0])

    def test_after_ecs_went_back_the_next_release_copies_what_runs(self):
        first = self.pin()
        self.ship(B, up=False)
        self.assertEqual(self.live(), first)
        self.ship(C)
        self.assertEqual(self.config()["containerDefinitions"][0]["image"], f"{REPO}@{IMAGE[C]}")

    def test_a_failed_rollout_can_be_tried_again_by_the_same_run(self):
        self.pin()
        event = self.event(B)
        first = self.api.release(event)
        self.stage.deployment["rolloutState"] = "FAILED"
        self.assertNotEqual(self.api.release(event)["deployment_id"], first["deployment_id"])


class NothingCameUp(Case):
    def test_first_start_with_no_definition_that_ever_came_up(self):
        self.stage.deploy(self.stage.terraform(A, "one"))
        for state in ("IN_PROGRESS", "FAILED"):
            self.stage.deployment["rolloutState"] = state
            with self.assertRaisesRegex(ValueError, "No definition has come up yet"):
                self.api.release(self.event(B))
        self.assertEqual((self.stage.updates, self.stage.count), ([], 1))
        self.assertIn("no earlier", self.api.status()["back"]["refused"])
        self.stage.came_up()
        self.ship(B)
        self.assertEqual(len(self.stage.updates), 1)

    def test_the_last_that_came_up_was_deregistered(self):
        first = self.pin()
        self.stage.definitions[first]["taskDefinition"]["status"] = "INACTIVE"
        with self.assertRaisesRegex(ValueError, "deregistered"):
            self.api.release(self.event(B))
        self.assertEqual(self.stage.updates, [])


class FromTheMovingTag(Case):
    """The one time staging goes from the tag to a digest."""

    def setUp(self):
        super().setUp()
        self.stage.deploy(self.stage.terraform(A, "one", image=f"{REPO}:family-stage"))
        self.stage.came_up()
        self.stage.items["family"] = {"stage": "family", "commit": B, "digest": IMAGE[B], "run_number": 10, "deployment_id": "x"}
        self.stage.running = IMAGE[B]

    def settings(self):
        return self.api.apply_settings({"action": "settings", "task_definition": self.stage.parameter})

    def test_the_running_image_goes_over_and_releases_go_on_from_there(self):
        self.assertFalse(self.api.is_pinned())
        new = self.stage.terraform(B, "one")
        self.settings()
        self.assertEqual(self.live(), new)
        self.assertTrue(self.api.is_pinned())
        self.stage.came_up()
        self.ship(C)
        self.assertEqual(self.config()["containerDefinitions"][0]["image"], f"{REPO}@{IMAGE[C]}")
        with self.assertRaisesRegex(ValueError, "Nothing proves"):
            self.back()

    def test_a_definition_older_than_the_tags_last_image_is_refused(self):
        self.stage.terraform(A, "one")
        with self.assertRaisesRegex(ValueError, f"staging runs {IMAGE[B]}, and it names {IMAGE[A]}"):
            self.settings()
        self.assertEqual(self.stage.updates, [])

    def test_the_tag_names_a_release_that_never_came_up(self):
        # The tag and the last release say B; ECS went back, and the task runs A.
        self.stage.running = IMAGE[A]
        for commit in (A, B):
            self.stage.terraform(commit, "one")
            with self.assertRaisesRegex(ValueError, "didn't come up"):
                self.settings()
        self.assertEqual(self.stage.updates, [])

    def test_no_task_or_no_digest_is_not_guessed(self):
        self.stage.terraform(B, "one")
        self.stage.running = None
        with self.assertRaisesRegex(RuntimeError, "one running"):
            self.settings()

    def test_which_way_it_goes_does_not_depend_on_reading_tags(self):
        self.stage.no_tags = True
        self.assertFalse(self.api.is_pinned())
        self.stage.deploy(self.stage.terraform(A, "one"))
        self.assertTrue(self.api.is_pinned())

    def test_it_fails_and_the_tag_still_works(self):
        self.stage.terraform(B, "one")
        self.settings()
        self.stage.failed_and_went_back()
        self.assertFalse(self.api.is_pinned())


class Settings(Case):
    def request(self, arn=None):
        return {"action": "settings", "task_definition": arn or self.stage.parameter}

    def test_terraforms_newest_runs_and_the_next_release_keeps_it(self):
        self.pin()
        self.ship(B)
        new = self.stage.terraform(B, "two")
        self.api.apply_settings(self.request())
        self.assertEqual(self.live(), new)
        self.stage.came_up()
        self.ship(C)
        self.assertEqual(self.config()["containerDefinitions"][0]["environment"], [{"name": "SETTING", "value": "two"}])

    def test_another_image_is_refused(self):
        self.pin()
        self.ship(B)
        self.stage.terraform(A, "two")
        with self.assertRaisesRegex(ValueError, "would change the API's image"):
            self.api.apply_settings(self.request())
        self.assertEqual(len(self.stage.updates), 1)

    def test_only_the_definition_terraform_named_last(self):
        first = self.pin()
        mine = self.stage.add(self.stage.definitions[first]["taskDefinition"], [])
        self.stage.terraform(A, "two")
        for arn in (first, mine):
            with self.assertRaisesRegex(ValueError, "newest definition is"):
                self.api.apply_settings(self.request(arn))
        self.stage.parameter = None
        with self.assertRaisesRegex(ValueError, "newest definition is None"):
            self.api.apply_settings(self.request(mine))
        self.assertEqual(self.stage.updates, [])

    def test_asked_twice_it_starts_once(self):
        self.pin()
        self.stage.terraform(A, "two")
        first = self.api.apply_settings(self.request())
        self.assertEqual(self.api.apply_settings(self.request()), first)
        self.stage.came_up()
        self.assertEqual(self.api.apply_settings(self.request()), first)
        self.assertEqual(len(self.stage.updates), 1)

    def test_a_lost_request_is_sent_again_after_the_waiting_time(self):
        self.pin()
        new, self.stage.lose = self.stage.terraform(A, "two"), "request"
        with self.assertRaises(TimeoutError):
            self.api.apply_settings(self.request())
        with self.assertRaisesRegex(RuntimeError, "uncertain"):
            self.api.apply_settings(self.request())
        self.stage.now += 300
        self.api.apply_settings(self.request())
        self.assertEqual(self.stage.updates, [new, new])

    def test_a_release_after_settings_that_failed_does_not_copy_them(self):
        self.pin()
        self.ship(B)
        self.stage.terraform(B, "two")
        self.api.apply_settings(self.request())
        self.stage.deployment["rolloutState"] = "FAILED"
        self.ship(C)
        self.assertEqual(self.config()["containerDefinitions"][0]["environment"][0]["value"], "one")

    def test_not_while_something_rolls_out_and_a_release_waits_for_it(self):
        self.pin()
        self.ship(B, up=None)
        self.stage.terraform(B, "two")
        with self.assertRaisesRegex(RuntimeError, "still rolling out"):
            self.api.apply_settings(self.request())
        self.stage.came_up()
        self.api.apply_settings(self.request())
        with self.assertRaisesRegex(RuntimeError, 'A "settings" is still rolling out'):
            self.api.release(self.event(C))
        self.stage.came_up()
        self.ship(C)
        self.assertEqual(self.config()["containerDefinitions"][0]["environment"][0]["value"], "two")


class ForgottenSettings(Case):
    def test_settings_nobody_started_are_said_until_they_run(self):
        first = self.pin()
        self.assertEqual(self.api.settings(), {"waiting": False, "registered": first, "running": first})
        new = self.stage.terraform(A, "two")
        said = {"waiting": True, "registered": new, "running": first, "since": "2026-01-02T03:04:05"}
        self.assertEqual(self.api.settings(), said)
        self.ship(B)  # a release doesn't bring them, and doesn't hide them
        self.assertEqual(self.api.settings(), said)
        self.stage.parameter = self.stage.terraform(B, "two")
        self.api.apply_settings({"action": "settings", "task_definition": self.stage.parameter})
        self.stage.came_up()
        self.assertFalse(self.api.settings()["waiting"])
        self.ship(C)
        self.assertFalse(self.api.settings()["waiting"])

    def test_settings_that_failed_and_a_missing_parameter_count_as_waiting(self):
        self.pin()
        self.stage.terraform(A, "two")
        self.api.apply_settings({"action": "settings", "task_definition": self.stage.parameter})
        self.stage.failed_and_went_back()
        self.assertTrue(self.api.settings()["waiting"])
        self.stage.parameter = None
        self.assertTrue(self.api.settings()["waiting"])

    def test_settings_that_failed_and_still_stand_there_count_as_waiting(self):
        self.pin()
        self.stage.terraform(A, "two")
        self.api.apply_settings({"action": "settings", "task_definition": self.stage.parameter})
        self.assertFalse(self.api.settings()["waiting"])
        self.stage.deployment["rolloutState"] = "FAILED"
        self.assertTrue(self.api.settings()["waiting"])

    def test_before_staging_is_pinned_no_parameter_is_no_alarm_but_a_forgotten_change_is(self):
        self.stage.deploy(self.stage.terraform(A, "one", image=f"{REPO}:family-stage"))
        self.stage.parameter = None
        self.assertFalse(self.api.settings()["waiting"])
        self.stage.terraform(A, "one")
        self.assertTrue(self.api.settings()["waiting"])


class Back(Case):
    def refused(self, why):
        updates, live = list(self.stage.updates), self.live()
        with self.assertRaisesRegex(ValueError, why):
            self.back()
        self.assertEqual((self.stage.updates, self.live()), (updates, live))
        self.assertRegex(self.api.status()["back"]["refused"], why)

    def test_a_version_proved_on_todays_database_comes_back(self):
        self.pin()
        self.ship(B)
        self.ship(C)
        self.prove(B, C)
        target = self.stage.updates[0]
        self.assertEqual(self.api.status()["back"], {"task_definition": target, "commit": B})
        self.back()
        self.assertEqual(self.live(), target)

    def test_a_version_without_proof_or_with_a_failed_one_does_not(self):
        self.pin()
        self.ship(B)
        self.ship(C)
        self.refused(f"Nothing proves that {B} works on the database {C} left")
        self.prove(C, B)  # the other way round says nothing
        self.refused("Nothing proves")
        self.prove(B, C, passed=False)
        self.refused("Nothing proves")

    def test_a_release_that_never_came_up_has_changed_the_database_too(self):
        self.pin()
        self.ship(B)
        self.ship(C, up=False)
        self.ship(D)
        self.prove(B, D)
        self.refused(f"Nothing proves that {B} works on the database {C} left")
        self.prove(B, C)
        self.back()
        self.assertEqual(self.config()["containerDefinitions"][0]["image"], f"{REPO}@{IMAGE[B]}")

    def test_never_to_a_release_that_was_replaced_before_it_came_up(self):
        self.pin()
        self.ship(B)
        self.ship(C, up=None)
        self.ship(D)
        for pair in ((B, C), (B, D), (C, D)):
            self.prove(*pair)
        self.back()
        self.assertEqual(self.config()["containerDefinitions"][0]["image"], f"{REPO}@{IMAGE[B]}")

    def test_out_of_a_release_that_is_still_failing(self):
        self.pin()
        self.ship(B)
        self.ship(C, up=None)
        self.refused("Nothing proves")
        self.prove(B, C)
        self.back()
        self.assertEqual(self.config()["containerDefinitions"][0]["image"], f"{REPO}@{IMAGE[B]}")

    def test_twice_goes_further_back_and_never_to_what_was_left(self):
        self.pin()
        for commit in (B, C, D):
            self.ship(commit)
        for pair in ((C, D), (B, C), (B, D)):
            self.prove(*pair)
        for commit in (C, B):
            self.back()
            self.stage.came_up()
            self.assertEqual(self.config()["containerDefinitions"][0]["image"], f"{REPO}@{IMAGE[commit]}")
        self.refused("isn't known|Nothing proves|no earlier")

    def test_a_lost_request_does_not_make_what_was_left_a_way_back(self):
        self.pin()
        self.ship(B)
        self.ship(C)
        self.prove(B, C)
        event, self.stage.lose = {"action": "back", "from": self.live()}, "request"
        with self.assertRaises(TimeoutError):
            self.api.back(event)
        self.stage.now += 300
        self.api.back(event)
        self.stage.came_up()
        self.assertEqual(self.config()["containerDefinitions"][0]["image"], f"{REPO}@{IMAGE[B]}")
        self.prove(C, B)
        self.refused("isn't known")  # the next one back is Terraform's first, not C

    def test_a_lost_request_is_checked_again_before_it_is_sent_again(self):
        self.pin()
        self.ship(B)
        self.ship(C)
        self.prove(B, C)
        event, self.stage.lose = {"action": "back", "from": self.live()}, "request"
        with self.assertRaises(TimeoutError):
            self.api.back(event)
        self.stage.now += 300
        self.prove(B, C, passed=False)
        with self.assertRaisesRegex(ValueError, "Nothing proves"):
            self.api.back(event)
        self.assertEqual(len(self.stage.updates), 3)

    def test_a_way_back_that_failed_unanswered_is_not_started_again(self):
        self.pin()
        self.ship(B)
        self.ship(C)
        self.prove(B, C)
        event, self.stage.lose = {"action": "back", "from": self.live()}, "answer"
        with self.assertRaises(TimeoutError):
            self.api.back(event)
        self.stage.failed_and_went_back()
        self.stage.now += 300
        with self.assertRaisesRegex(ValueError, "isn't known"):
            self.api.back(event)  # B failed, and what ran before it is Terraform's first, of no known version
        self.assertEqual(len(self.stage.updates), 3)

    def test_out_of_a_release_whose_answer_got_lost(self):
        self.pin()
        self.ship(B)
        self.stage.lose = "answer"
        with self.assertRaises(TimeoutError):
            self.api.release(self.event(C))
        self.stage.came_up()
        self.prove(B, C)
        self.back()
        self.assertEqual(self.config()["containerDefinitions"][0]["image"], f"{REPO}@{IMAGE[B]}")

    def test_never_to_what_was_left_also_when_ecs_returned_to_it(self):
        self.pin()
        self.ship(B)
        self.ship(C)
        self.prove(B, C)
        self.back()
        self.stage.failed_and_went_back()  # B doesn't come up, and ECS returns to C
        self.ship(D)
        self.prove(C, B)
        self.prove(C, D)
        self.refused("isn't known")

    def test_not_out_of_something_started_by_hand_that_has_not_come_up(self):
        self.pin()
        self.ship(B)
        self.ship(C)
        self.api.release(self.event(C))  # seen as up
        self.prove(B, C)
        copied = {k: v for k, v in self.config().items() if k in pinned.TASK_FIELDS}
        self.stage.deploy(self.stage.add(copied, []))
        with self.assertRaisesRegex(RuntimeError, "wasn't started here"):
            self.back()
        self.assertEqual(len(self.stage.updates), 2)

    def test_asked_twice_it_goes_back_once(self):
        self.pin()
        self.ship(B)
        self.ship(C)
        self.prove(B, C)
        event = {"action": "back", "from": self.live()}
        first = self.api.back(event)
        self.assertEqual(self.api.back(event), first)
        self.stage.came_up()
        self.assertEqual(self.api.back(event), first)
        self.assertEqual(len(self.stage.updates), 3)

    def test_settings_alone_need_no_proof_since_the_version_is_the_same(self):
        self.pin()
        self.ship(B)
        before = self.live()
        self.stage.terraform(B, "two")
        self.api.apply_settings({"action": "settings", "task_definition": self.stage.parameter})
        self.back()  # also while they are still failing
        self.stage.came_up()
        self.assertEqual(self.live(), before)
        self.assertTrue(self.api.settings()["waiting"])

    def test_not_from_something_else_than_what_runs(self):
        first = self.pin()
        self.ship(B)
        self.prove(A, B)
        with self.assertRaisesRegex(ValueError, "Family staging runs"):
            self.api.back({"action": "back", "from": first})

    def test_nothing_earlier_a_lost_image_or_a_deregistered_definition(self):
        self.pin()
        self.refused("no earlier")
        self.ship(B)
        self.ship(C)
        self.prove(B, C)
        target = self.stage.updates[0]
        self.stage.gone.add(IMAGE[B])
        self.refused("isn't in the repository any more")
        self.stage.gone.clear()
        self.stage.definitions[target]["taskDefinition"]["status"] = "INACTIVE"
        self.refused("deregistered")

    def test_a_definition_somebody_started_by_hand_has_no_known_version(self):
        self.pin()
        self.ship(B)
        self.api.release(self.event(B))  # seen as up
        copied = {k: v for k, v in self.config().items() if k in pinned.TASK_FIELDS}
        self.stage.deploy(self.stage.add(copied, []))
        self.stage.came_up()
        self.refused("isn't known which versions")


class WaysIn(unittest.TestCase):
    class Asked:
        def __init__(self, on, broken=False):
            self.on, self.broken = on, broken

        def is_pinned(self):
            return self.on

        def release(self, event):
            return {**event, "deployment_id": "pinned"}

        def settings(self):
            if self.broken:
                raise PermissionError("no")
            return {"waiting": True}

        def status(self):
            return "status"

        def apply_settings(self, event):
            return "settings"

        back = apply_settings

    RELEASE = {"commit": A, "digest": IMAGE[A], "run_number": 1}

    def ask(self, event, qualifier="", **stage):
        return module.dispatch(event, qualifier, self.Asked(**{"on": True, **stage}), lambda e: {**e, "deployment_id": "tag"})

    def test_what_the_service_runs_decides_the_way_and_every_release_says_what_waits(self):
        self.assertEqual(self.ask(self.RELEASE), {**self.RELEASE, "deployment_id": "pinned", "settings": {"waiting": True}})
        self.assertEqual(self.ask(self.RELEASE, on=False)["deployment_id"], "tag")
        self.assertEqual(self.ask(self.RELEASE, broken=True)["settings"], {"waiting": None, "error": "PermissionError"})

    def test_an_operator_cannot_choose_an_image_and_ci_cannot_go_back_or_start_settings(self):
        with self.assertRaisesRegex(ValueError, "operator may ask"):
            self.ask(self.RELEASE, "operator")
        arn = TD + "3"
        for event in ({"action": "back", "from": arn}, {"action": "settings", "task_definition": arn}, {"action": "status"}):
            self.ask(event, "operator")
            with self.assertRaises(ValueError):
                self.ask(event)
            with self.assertRaisesRegex(ValueError, "Unknown way in"):
                self.ask(event, "other")

    def test_malformed_requests(self):
        arn = TD + "3"
        for event in (None, [], {}, {"action": ["back"]}, {"action": "look"}, {"action": "back"}, {"action": "back", "from": arn, "image": "x"},
                      {"action": "back", "from": arn.replace("family:", "other:")}, {"action": "back", "from": arn + "x"},
                      {"action": "settings", "task_definition": 3}):
            with self.subTest(event=event), self.assertRaises(ValueError):
                self.ask(event, "operator")
        for event in (None, {}, {**self.RELEASE, "task_definition": arn}, {**self.RELEASE, "commit": "main"}, {"action": "look", "x": 1}):
            with self.subTest(event=event), self.assertRaises(ValueError):
                self.ask(event)

    def test_the_look_is_a_metric(self):
        self.assertEqual(self.ask({"action": "look"}), {"waiting": True})
        line = json.loads(module.metric({"waiting": True}, 1.5))
        self.assertEqual((line["SettingsWaiting"], line["_aws"]["Timestamp"]), (1, 1500))


class Terraform(unittest.TestCase):
    TF = (ROOT / "family-stage-api.tf").read_text()

    def block(self, kind, name):
        return self.TF.split(f'{kind} "{name}" {{')[1].split("\n}")[0]

    def test_the_function_may_do_this_and_nothing_more(self):
        policy = self.block('resource "aws_iam_role_policy"', "family_stage_api_release")
        actions = {a for a in re.findall(r'"([a-z0-9]+:[A-Z][A-Za-z*]+)"', policy) if not a.startswith("aws:")}
        self.assertEqual(actions - {"dynamodb:LeadingKeys", "ecs:CreateAction", "iam:PassedToService"}, {
            "logs:CreateLogStream", "logs:PutLogEvents", "ecr:BatchGetImage", "ecr:PutImage", "ecs:DescribeServices",
            "ecs:UpdateService", "ecs:RegisterTaskDefinition", "ecs:TagResource", "ecs:ListTasks", "ecs:DescribeTasks",
            "ecs:DescribeTaskDefinition", "ecs:ListTagsForResource", "iam:PassRole", "ssm:GetParameter", "dynamodb:GetItem", "dynamodb:PutItem"})
        # Only the two actions that take no resource have none, each with a condition.
        self.assertEqual(len(re.findall(r'Resource\s*= "\*"\n\s*Condition', policy)), 2)
        self.assertEqual(len(re.findall(r'Resource\s*= "\*"', policy)), 2)
        # It reads the proofs of what works on today's database, and can't write one.
        statement = policy.split('"runs-on#*"')[0].rsplit("{\n", 1)[1]
        self.assertIn('Action = "dynamodb:GetItem"', statement)
        self.assertEqual(policy.count("dynamodb:PutItem"), 1)

    def test_the_tags_it_may_set_are_the_ones_it_sets(self):
        self.assertEqual(self.TF.count('"aws:TagKeys" = ["FamilyCommit", "ReleaseBroker", "SettingsFrom"]'), 2)
        self.assertIn(f'"aws:RequestTag/ReleaseBroker" = "{pinned.BROKER}"', self.TF)

    def test_both_files_and_the_parameter_are_in_the_function(self):
        self.assertIn('content  = file("${path.module}/family-stage-api/pinned.py")', self.TF)
        self.assertRegex(self.TF, r"SETTINGS_PARAMETER\s*= local.family_api_settings")
        self.assertIn(f'family_api_settings = "{PARAMETER}"', self.TF)

    def test_the_alias_the_look_and_the_alarm(self):
        self.assertRegex(self.block('resource "aws_lambda_alias"', "family_stage_api_operator"), r'name\s*= "operator"')
        self.assertIn('jsonencode({ action = "look" })', self.block('resource "aws_cloudwatch_event_target"', "family_stage_settings"))
        alarm = self.block('resource "aws_cloudwatch_metric_alarm"', "family_stage_settings")
        line = json.loads(module.metric({"waiting": False}, 1))["_aws"]["CloudWatchMetrics"][0]
        self.assertIn(f'"{line["Namespace"]}"', alarm)
        self.assertIn(f'"{line["Metrics"][0]["Name"]}"', alarm)
        self.assertRegex(alarm, r'treat_missing_data\s*= "breaching"')
        name = re.search(r'alarm_name\s*= "([^"]+)"', alarm)[1]
        self.assertIn(f":alarm:{name}\"", (ROOT / "cost-alerts.tf").read_text())


if __name__ == "__main__":
    unittest.main(buffer=True)
