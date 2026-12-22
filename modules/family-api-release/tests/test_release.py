import copy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from release import Release, handler

ACCOUNT = "111122223333"
REGION = "us-west-1"
REPO = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/family-prod/api"
SERVICE = f"arn:aws:ecs:{REGION}:{ACCOUNT}:service/family-prod/family-prod"
TASK = f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/family-prod:"
ROLE = f"arn:aws:iam::{ACCOUNT}:role/family-prod-task"
BASE, NEXT, THIRD = (letter * 40 for letter in "abc")
IMAGES = {commit: f"sha256:{commit[0] * 64}" for commit in (BASE, NEXT, THIRD)}


class Table:
    def __init__(self, items=None):
        self.items = copy.deepcopy(items or {})
        self.fail_on_phase = None
        self.delay_on_phase = None
        self.delayed = None

    def get_item(self, *, Key, ConsistentRead):
        assert ConsistentRead
        return {"Item": copy.deepcopy(self.items.get(next(iter(Key.values())), {}))}

    def put_item(self, *, Item, **condition):
        if self.fail_on_phase is not None and Item.get("phase") == self.fail_on_phase:
            raise TimeoutError("journal write failed before persistence")
        if self.delay_on_phase is not None and Item.get("phase") == self.delay_on_phase:
            self.delayed = dict(copy.deepcopy(condition), Item=copy.deepcopy(Item))
            raise TimeoutError("journal write still in flight")
        self.write(Item=Item, **condition)

    def write(self, *, Item, ConditionExpression, ExpressionAttributeNames, ExpressionAttributeValues=None):
        stored = self.items.get(Item["service"])
        if ConditionExpression == "attribute_not_exists(#key)":
            met = ExpressionAttributeNames == {"#key": "service"} and stored is None
        else:
            assert ConditionExpression == "#key = :read" and ExpressionAttributeNames == {"#key": "version"}
            met = stored is not None and stored["version"] == ExpressionAttributeValues[":read"]
        if not met:
            raise ConditionFailed("the journal changed since it was read")
        self.items[Item["service"]] = copy.deepcopy(Item)


class ConditionFailed(Exception):
    pass


class Ecr:
    def __init__(self):
        self.images = IMAGES.copy()

    def batch_get_image(self, *, repositoryName, imageIds):
        assert repositoryName == "family-prod/api"
        digest = imageIds[0]["imageDigest"]
        if digest not in self.images.values():
            return {"images": [], "failures": [{"failureCode": "ImageNotFound"}]}
        return {"images": [{"imageId": {"imageDigest": digest, "imageTag": tag}} for tag in ("first", "second")]}


class Ecs:
    def __init__(self):
        self.current = TASK + "1"
        self.definitions = {
            self.current: {
                "taskDefinition": {
                    "taskDefinitionArn": self.current,
                    "family": "family-prod",
                    "taskRoleArn": ROLE,
                    "executionRoleArn": ROLE + "-execution",
                    "containerDefinitions": [
                        {"name": "api", "image": f"{REPO}@{IMAGES[BASE]}"},
                        {"name": "zero-cache", "image": f"example/zero@{IMAGES[BASE]}"},
                    ],
                    "status": "ACTIVE",
                },
                "tags": [{"key": "FamilyCommit", "value": BASE}],
            }
        }
        self.desired = 1
        self.running = None  # Tasks running, when that differs from the desired count.
        self.rollout = "COMPLETED"
        self.updated = []
        self.lost_response = False
        self.lost_request = False
        self.reported_revision = None
        self.deployment_id = 1

    def describe_services(self, *, cluster, services):
        assert cluster == "family-prod" and services == ["family-prod"]
        revision = self.reported_revision or self.current
        return {
            "services": [{
                "serviceArn": SERVICE,
                "taskDefinition": revision,
                "status": "ACTIVE",
                "desiredCount": self.desired,
                "runningCount": self.desired if self.running is None else self.running,
                "deployments": [{
                    "status": "PRIMARY",
                    "id": str(1 if self.reported_revision else self.deployment_id),
                    "taskDefinition": revision,
                    "rolloutState": self.rollout,
                }],
            }]
        }

    def describe_task_definition(self, *, taskDefinition, include):
        assert include == ["TAGS"]
        return copy.deepcopy(self.definitions[taskDefinition])

    def register_task_definition(self, *, tags, **definition):
        assert "taskDefinitionArn" not in definition and "status" not in definition
        revision = TASK + str(len(self.definitions) + 1)
        definition.update(taskDefinitionArn=revision, status="ACTIVE")
        self.definitions[revision] = {"taskDefinition": definition, "tags": tags}
        return {"taskDefinition": {"taskDefinitionArn": revision}}

    def deploy(self, revision):
        # Like ECS, naming the revision the service already runs starts no new deployment.
        if self.current != revision:
            self.deployment_id += 1
        self.current = revision

    def update_service(self, *, cluster, service, taskDefinition, forceNewDeployment=False):
        assert cluster == service == "family-prod"
        self.updated.append(taskDefinition)
        if self.lost_request:
            raise TimeoutError("request lost before it reached ECS")
        self.deploy(taskDefinition)
        if forceNewDeployment:
            self.deployment_id += 1
            self.rollout = "IN_PROGRESS"
        if self.lost_response:
            raise TimeoutError("response lost after the service changed")
        return {"service": {
            "taskDefinition": taskDefinition,
            "deployments": [{
                "status": "PRIMARY", "id": str(self.deployment_id), "taskDefinition": taskDefinition,
                "rolloutState": self.rollout,
            }],
        }}


class BarrierTests(unittest.TestCase):
    @patch.dict(sys.modules, {"boto3": None})
    def test_barrier_completes_without_loading_aws_clients(self):
        self.assertEqual(handler({"action": "barrier"}, None), {"phase": "drained"})

    @patch.dict(sys.modules, {"boto3": None})
    def test_barrier_refuses_release_fields_without_loading_aws_clients(self):
        with self.assertRaisesRegex(ValueError, "Unexpected fields for the Family release barrier"):
            handler({"action": "barrier", "run_number": 2}, None)


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.ecr = Ecr()
        self.ecs = Ecs()
        self.journal = Table()
        self.tested = Table({
            commit: {"commit": commit, "digest": digest, "stage_run_id": str(i)}
            for i, (commit, digest) in enumerate(IMAGES.items(), 1)
        })
        self.confirm_bootstrap()

    def confirm_bootstrap(self, commit=BASE):
        return self.dispatch("confirm_bootstrap", 1, commit=commit, digest=IMAGES[commit])

    def dispatch(self, action, run=2, **fields):
        # Create a fresh handler instance for every request. Only AWS state survives.
        return Release(self.ecr, self.ecs, self.journal, self.tested, "family-prod/api", REPO, SERVICE).dispatch({
            "action": action,
            "run_number": run,
            **fields,
        })

    def promote(self, commit=NEXT, run=2):
        return self.dispatch("promote", run, commit=commit, digest=IMAGES[commit])

    def prepare_settings(self, commit=BASE, approved=True):
        revision = TASK + "12"
        response = copy.deepcopy(self.ecs.definitions[TASK + "1"])
        response["taskDefinition"]["taskDefinitionArn"] = revision
        api, sidecar = response["taskDefinition"]["containerDefinitions"]
        api["image"] = f"{REPO}@{IMAGES[commit]}"
        sidecar["image"] = f"example/zero@{IMAGES[THIRD]}"
        response["tags"] = [{"key": "FamilyCommit", "value": commit}]
        if approved:
            response["tags"].append({"key": "FamilySettingsApproved", "value": "owner"})
        self.ecs.definitions[revision] = response
        return revision

    def promote_settings(self, revision, commit=BASE, run=2):
        return self.dispatch(
            "promote_settings", run, commit=commit, digest=IMAGES[commit], task_definition=revision,
        )

    def test_promote_pins_the_digest_and_preserves_other_containers(self):
        result = self.promote()
        revision = self.ecs.definitions[result["task_definition"]]["taskDefinition"]
        self.assertEqual(revision["containerDefinitions"][0]["image"], f"{REPO}@{IMAGES[NEXT]}")
        self.assertEqual(revision["containerDefinitions"][1]["image"], f"example/zero@{IMAGES[BASE]}")
        self.assertEqual(revision["executionRoleArn"], ROLE + "-execution")
        self.assertEqual(result["phase"], "submitted")
        self.assertEqual(self.dispatch("confirm")["phase"], "confirmed")

    def test_copied_image_alone_is_not_a_successful_staging_smoke(self):
        del self.tested.items[NEXT]
        with self.assertRaisesRegex(ValueError, "no successful staging smoke receipt"):
            self.promote()
        self.assertEqual(self.ecs.updated, [])
        self.assertEqual(len(self.ecs.definitions), 1)
        self.assertEqual(self.journal.items["family-prod"]["request"]["action"], "confirm_bootstrap")

    def test_staged_digest_must_match_the_image_copied_to_production(self):
        self.ecr.images[NEXT] = IMAGES[THIRD]
        with self.assertRaisesRegex(ValueError, "absent from the production repository"):
            self.promote()
        self.assertEqual(self.ecs.updated, [])

    def test_bootstrap_has_to_be_confirmed_and_have_required_staging_evidence(self):
        self.journal = Table()
        with self.assertRaisesRegex(ValueError, "Confirm the staging-tested bootstrap"):
            self.promote()
        del self.tested.items[BASE]
        with self.assertRaisesRegex(ValueError, "no successful staging smoke receipt"):
            self.confirm_bootstrap()
        self.assertEqual(self.ecs.updated, [])

    def test_status_says_who_owns_the_release_and_changes_nothing(self):
        def status():
            before = copy.deepcopy(self.journal.items)
            told = Release(self.ecr, None, self.journal, self.tested, "family-prod/api", REPO, SERVICE).dispatch({"action": "status"})
            self.assertEqual(self.journal.items, before)
            return told

        self.assertEqual(status(), {"run_number": 1, "phase": "confirmed", "last_good": BASE, "previous_good": None})
        self.promote()
        self.assertEqual(status(), {"run_number": 2, "phase": "submitted", "last_good": BASE, "previous_good": None})
        self.dispatch("confirm")
        self.assertEqual(status(), {"run_number": 2, "phase": "confirmed", "last_good": NEXT, "previous_good": BASE})
        self.journal = Table()
        self.assertEqual(status(), {"phase": "none"})

    def test_the_bootstrap_confirmed_is_the_one_that_was_checked(self):
        self.journal = Table()
        with self.assertRaisesRegex(ValueError, "not the release that was checked"):
            self.confirm_bootstrap(NEXT)
        self.assertEqual(self.journal.items, {})
        # A lost answer can be asked for again.
        self.assertEqual(self.confirm_bootstrap(), self.confirm_bootstrap())

    def test_a_wrong_tag_does_not_block_a_digest_uploaded_under_another_tag(self):
        self.ecr.images[NEXT] = IMAGES[THIRD]
        self.ecr.images["candidate"] = IMAGES[NEXT]
        self.assertEqual(self.promote()["digest"], IMAGES[NEXT])

    def test_retry_reconciles_a_lost_response_without_registering_or_updating_again(self):
        self.ecs.lost_response = True
        with self.assertRaises(TimeoutError):
            self.promote()
        self.assertEqual(self.journal.items["family-prod"]["phase"], "submitting")
        self.ecs.lost_response = False
        result = self.promote()
        self.assertEqual(result["phase"], "submitted")
        self.assertEqual(len(self.ecs.definitions), 2)
        self.assertEqual(self.ecs.updated, [TASK + "2"])

    def test_lost_update_response_and_stale_baseline_cannot_complete_a_rollback(self):
        self.ecs.lost_response = True
        with self.assertRaises(TimeoutError):
            self.promote()
        self.ecs.lost_response = False
        self.ecs.reported_revision = TASK + "1"
        self.assertEqual(self.ecs.current, TASK + "2")  # ECS accepted the request but reads lag.

        # A baseline read alone proves nothing. The rollback is its own acknowledged write.
        self.assertEqual(self.dispatch("rollback")["phase"], "rolling_back")
        self.assertEqual(self.ecs.updated, [TASK + "2", TASK + "1"])
        self.assertEqual(self.ecs.current, TASK + "1")
        with self.assertRaisesRegex(ValueError, "roll back workflow run 2 first"):
            self.promote(THIRD, 3)
        self.ecs.reported_revision = None
        self.assertEqual(self.dispatch("rollback")["phase"], "rolled_back")

    def test_a_submission_that_never_reached_ecs_ends_rolled_back_and_frees_the_next_run(self):
        self.ecs.lost_request = True
        with self.assertRaises(TimeoutError):
            self.promote()
        self.ecs.lost_request = False
        self.assertEqual(self.ecs.current, TASK + "1")

        # The candidate is never sent twice, reported as submitted, or confirmed.
        with self.assertRaisesRegex(ValueError, "Request rollback with this run number"):
            self.promote()
        with self.assertRaisesRegex(ValueError, "Only a submitted release"):
            self.dispatch("confirm")
        with self.assertRaisesRegex(ValueError, "roll back workflow run 2 first"):
            self.promote(NEXT, 3)
        self.assertEqual(self.ecs.updated, [TASK + "2"])

        restored = self.dispatch("rollback")
        self.assertEqual((restored["phase"], restored["task_definition"]), ("rolled_back", TASK + "1"))
        self.assertEqual(self.journal.items["family-prod"]["last_good"]["task_definition"], TASK + "1")
        self.assertEqual(self.promote(NEXT, 3)["phase"], "submitted")
        self.assertEqual(self.dispatch("confirm", 3)["phase"], "confirmed")

    def test_lost_submission_waits_for_a_matching_primary_with_an_id(self):
        self.ecs.lost_response = True
        with self.assertRaises(TimeoutError):
            self.promote()
        self.ecs.lost_response = False
        response = self.ecs.describe_services(cluster="family-prod", services=["family-prod"])
        primary = response["services"][0]["deployments"][0]
        primary.pop("id")
        with patch.object(self.ecs, "describe_services", return_value=response):
            with self.assertRaisesRegex(ValueError, "Request rollback"):
                self.promote()
        self.assertEqual(self.journal.items["family-prod"]["phase"], "submitting")
        self.assertEqual(self.promote()["phase"], "submitted")
        self.ecs.deployment_id += 1  # Another deployment of the same task revision.
        with self.assertRaisesRegex(ValueError, "not running and healthy"):
            self.dispatch("confirm")
        self.assertEqual(self.ecs.updated, [TASK + "2"])

    def test_submission_without_a_recorded_deployment_id_cannot_be_confirmed(self):
        self.promote()
        self.journal.items["family-prod"]["deployment_id"] = None
        with self.assertRaisesRegex(ValueError, "not running and healthy"):
            self.dispatch("confirm")
        self.assertEqual(self.dispatch("rollback")["phase"], "rolled_back")

    def test_a_lost_rollback_request_can_be_retried(self):
        self.promote()
        self.ecs.lost_request = True
        with self.assertRaises(TimeoutError):
            self.dispatch("rollback")
        self.assertEqual(self.journal.items["family-prod"]["phase"], "rolling_back")
        self.ecs.lost_request = False
        self.assertEqual(self.dispatch("rollback")["phase"], "rolled_back")
        self.assertEqual(self.ecs.current, TASK + "1")

    def test_a_candidate_that_lands_after_the_rollback_can_be_rolled_back_again(self):
        self.ecs.lost_request = True
        with self.assertRaises(TimeoutError):
            self.promote()
        self.ecs.lost_request = False
        self.assertEqual(self.dispatch("rollback")["phase"], "rolled_back")
        self.ecs.deploy(TASK + "2")  # The original request takes effect late.
        with self.assertRaisesRegex(ValueError, "last confirmed Family release"):
            self.promote(THIRD, 3)
        self.assertEqual(self.dispatch("rollback")["phase"], "rolled_back")
        self.assertEqual(self.ecs.current, TASK + "1")

    def test_rollback_finishes_after_another_deployment_of_the_baseline_replaces_its_own(self):
        self.promote()
        self.ecs.rollout = "IN_PROGRESS"
        self.assertEqual(self.dispatch("rollback")["phase"], "rolling_back")
        # ECS falls back to the candidate, then the operator attaches the baseline.
        self.ecs.deploy(TASK + "2")
        self.ecs.deploy(TASK + "1")
        self.ecs.rollout = "COMPLETED"
        self.assertEqual(self.dispatch("rollback")["phase"], "rolled_back")

    def test_acknowledged_update_and_stale_baseline_must_request_rollback(self):
        self.promote()
        self.ecs.reported_revision = TASK + "1"
        self.assertEqual(self.ecs.current, TASK + "2")

        self.assertEqual(self.dispatch("rollback")["phase"], "rolling_back")
        self.assertEqual(self.ecs.updated, [TASK + "2", TASK + "1"])
        self.assertEqual(self.ecs.current, TASK + "1")
        self.ecs.reported_revision = None
        self.assertEqual(self.dispatch("rollback")["phase"], "rolled_back")
        self.assertEqual(self.ecs.deployment_id, 3)  # One deployment out and one back.

    def test_a_confirmed_release_that_breaks_later_can_be_replaced(self):
        self.promote()
        self.dispatch("confirm")
        self.ecs.running = 0  # The confirmed release is crash-looping.
        restored = self.dispatch("promote_previous", 3)
        self.assertEqual((restored["phase"], restored["task_definition"]), ("submitted", TASK + "1"))
        self.ecs.running = 1
        self.assertEqual(self.dispatch("confirm", 3)["phase"], "confirmed")

    def test_a_broken_baseline_does_not_lock_out_a_fix(self):
        self.ecs.running = 0
        self.promote()
        with self.assertRaisesRegex(ValueError, "not running and healthy"):
            self.dispatch("confirm")
        with self.assertRaisesRegex(ValueError, "roll back workflow run 2 first"):
            self.promote(THIRD, 3)
        # The restored release is as broken as before, so it is never called rolled back.
        self.assertEqual(self.dispatch("rollback")["phase"], "rolling_back")
        self.assertEqual(self.promote(THIRD, 3)["phase"], "submitted")
        self.ecs.running = 1
        self.assertEqual(self.dispatch("confirm", 3)["phase"], "confirmed")

    def test_a_new_run_cannot_start_before_ecs_acknowledges_the_rollback(self):
        self.promote()
        self.ecs.lost_request = True
        with self.assertRaises(TimeoutError):
            self.dispatch("rollback")
        self.ecs.lost_request = False
        self.ecs.reported_revision = TASK + "1"  # A stale read is not an acknowledgement.
        with self.assertRaisesRegex(ValueError, "roll back workflow run 2 first"):
            self.promote(THIRD, 3)
        self.assertEqual(self.ecs.updated, [TASK + "2", TASK + "1"])

    def test_a_restored_release_that_breaks_is_not_still_reported_rolled_back(self):
        self.promote()
        self.assertEqual(self.dispatch("rollback")["phase"], "rolled_back")
        self.ecs.running = 0
        self.assertEqual(self.dispatch("rollback")["phase"], "rolling_back")
        self.assertEqual(self.promote(THIRD, 3)["phase"], "submitted")

    def test_a_journal_write_that_lands_late_cannot_undo_the_recovery(self):
        self.journal.delay_on_phase = "submitted"
        with self.assertRaises(TimeoutError):
            self.promote()
        self.journal.delay_on_phase = None
        self.assertEqual(self.dispatch("rollback")["phase"], "rolled_back")
        with self.assertRaises(ConditionFailed):
            self.journal.write(**self.journal.delayed)
        self.assertEqual(self.journal.items["family-prod"]["phase"], "rolled_back")

    def test_replaying_the_promotion_after_a_rollback_does_not_repeat_an_old_answer(self):
        self.ecs.lost_request = True
        with self.assertRaises(TimeoutError):
            self.promote()
        self.ecs.lost_request = False
        self.assertEqual(self.dispatch("rollback")["phase"], "rolled_back")
        self.ecs.deploy(TASK + "2")  # The original request takes effect late.
        self.assertEqual(self.promote()["phase"], "rolled_back")
        self.assertEqual(self.ecs.current, TASK + "1")

    def test_a_candidate_landing_before_the_rollback_is_recorded_is_rolled_back_too(self):
        self.ecs.lost_request = True
        with self.assertRaises(TimeoutError):
            self.promote()
        self.ecs.lost_request = False
        self.journal.fail_on_phase = "rolled_back"
        with self.assertRaises(TimeoutError):
            self.dispatch("rollback")
        self.journal.fail_on_phase = None
        self.ecs.deploy(TASK + "2")
        self.ecs.reported_revision = TASK + "1"  # Reads still show the original deployment.
        self.assertEqual(self.dispatch("rollback")["phase"], "rolling_back")
        self.assertEqual(self.ecs.current, TASK + "1")
        self.ecs.reported_revision = None
        self.assertEqual(self.dispatch("rollback")["phase"], "rolled_back")

    def test_an_old_deployment_of_the_previous_release_cannot_confirm_its_return(self):
        for lost in (True, False):
            with self.subTest(lost=lost):
                self.setUp()
                self.promote()
                self.dispatch("confirm")
                self.ecs.lost_request = lost
                if lost:
                    with self.assertRaises(TimeoutError):
                        self.dispatch("promote_previous", 3)
                else:
                    self.dispatch("promote_previous", 3)
                self.ecs.lost_request = False
                self.ecs.reported_revision = TASK + "1"  # A stale read of its first deployment.
                if lost:
                    with self.assertRaisesRegex(ValueError, "Request rollback with this run number"):
                        self.dispatch("promote_previous", 3)
                with self.assertRaisesRegex(ValueError, "submitted release|not running and healthy"):
                    self.dispatch("confirm", 3)
                self.assertEqual(self.journal.items["family-prod"]["last_good"]["task_definition"], TASK + "2")

    def test_a_new_run_waits_for_an_unfinished_restore(self):
        self.promote()
        self.ecs.rollout = "IN_PROGRESS"
        self.assertEqual(self.dispatch("rollback")["phase"], "rolling_back")
        with self.assertRaisesRegex(ValueError, "roll back workflow run 2 first"):
            self.promote(THIRD, 3)
        self.ecs.rollout = "FAILED"
        self.assertEqual(self.promote(THIRD, 3)["phase"], "submitted")

    def test_a_failed_restore_is_deployed_again(self):
        self.promote()
        self.ecs.rollout = "IN_PROGRESS"
        self.dispatch("rollback")
        self.ecs.rollout, self.ecs.running = "FAILED", 0
        self.assertEqual(self.dispatch("rollback")["phase"], "rolling_back")
        self.assertEqual((self.ecs.deployment_id, self.ecs.rollout), (4, "IN_PROGRESS"))
        self.ecs.rollout, self.ecs.running = "COMPLETED", 1
        self.assertEqual(self.dispatch("rollback")["phase"], "rolled_back")
        self.assertEqual(self.ecs.deployment_id, 4)

    def test_promoting_the_live_commit_replaces_its_failed_deployment(self):
        self.ecs.rollout, self.ecs.running = "FAILED", 0
        self.promote(BASE)
        self.assertEqual((self.ecs.current, self.ecs.deployment_id), (TASK + "1", 2))
        self.ecs.rollout, self.ecs.running = "COMPLETED", 1
        self.assertEqual(self.dispatch("confirm")["phase"], "confirmed")

    def test_a_lost_redeploy_of_the_live_commit_is_not_reported_submitted(self):
        self.ecs.rollout, self.ecs.running = "FAILED", 0
        update = self.ecs.update_service

        def lose_the_redeploy(**request):
            self.ecs.lost_request = request.get("forceNewDeployment", False)
            return update(**request)

        with patch.object(self.ecs, "update_service", side_effect=lose_the_redeploy):
            with self.assertRaises(TimeoutError):
                self.promote(BASE)
        self.ecs.lost_request = False
        with self.assertRaisesRegex(ValueError, "Request rollback with this run number"):
            self.promote(BASE)
        self.assertEqual(self.dispatch("rollback")["phase"], "rolling_back")
        self.ecs.rollout, self.ecs.running = "COMPLETED", 1
        self.assertEqual(self.dispatch("rollback")["phase"], "rolled_back")

    def test_an_old_deployment_of_a_settings_revision_cannot_answer_for_a_lost_request(self):
        revision = self.prepare_settings()
        self.promote_settings(revision)
        self.dispatch("rollback")
        self.ecs.lost_request = True
        with self.assertRaises(TimeoutError):
            self.promote_settings(revision, run=3)
        self.ecs.lost_request = False
        self.ecs.reported_revision = revision  # A stale read of run 2's deployment.
        with self.assertRaisesRegex(ValueError, "Request rollback with this run number"):
            self.promote_settings(revision, run=3)
        self.ecs.reported_revision = None
        self.assertEqual(self.dispatch("rollback", 3)["phase"], "rolled_back")

    def test_a_failed_check_before_the_ecs_request_can_be_retried(self):
        with patch.object(self.ecr, "batch_get_image", side_effect=[
            self.ecr.batch_get_image(repositoryName="family-prod/api", imageIds=[{"imageDigest": IMAGES[NEXT]}]),
            TimeoutError("read throttled"),
        ]):
            with self.assertRaises(TimeoutError):
                self.promote()
        self.assertEqual(self.journal.items["family-prod"]["phase"], "prepared")
        self.assertEqual(self.promote()["phase"], "submitted")
        self.assertEqual(self.ecs.updated, [TASK + "2"])

    def test_promote_previous_cannot_bring_back_the_release_it_replaced(self):
        self.promote()
        self.dispatch("confirm")
        self.dispatch("promote_previous", 3)
        self.dispatch("confirm", 3)
        with self.assertRaisesRegex(ValueError, "no previous confirmed"):
            self.dispatch("promote_previous", 4)
        self.assertEqual(self.ecs.current, TASK + "1")

    def test_settings_registered_for_an_older_release_cannot_replace_a_newer_image(self):
        revision = self.prepare_settings()  # Approved on BASE, before NEXT ships.
        self.promote()
        self.dispatch("confirm")
        with self.assertRaisesRegex(ValueError, "last confirmed commit and image"):
            self.promote_settings(revision, run=3)
        self.assertNotIn(revision, self.ecs.updated)

    def test_same_run_cannot_change_candidate_and_later_run_cannot_steal_pending_release(self):
        self.promote()
        with self.assertRaisesRegex(ValueError, "same run cannot change"):
            self.promote(THIRD)
        with self.assertRaisesRegex(ValueError, "roll back workflow run 2 first"):
            self.promote(THIRD, 3)
        self.dispatch("confirm")
        self.promote(THIRD, 3)
        with self.assertRaisesRegex(ValueError, "newer workflow run"):
            self.dispatch("rollback", 2)

    def test_only_healthy_running_target_can_be_marked_good(self):
        self.promote()
        self.ecs.rollout = "IN_PROGRESS"
        with self.assertRaisesRegex(ValueError, "not running and healthy"):
            self.dispatch("confirm")
        self.assertEqual(self.journal.items["family-prod"]["last_good"]["digest"], IMAGES[BASE])

    def test_same_run_rolls_back_once_to_its_original_staged_revision(self):
        self.promote()
        rollback = self.dispatch("rollback")
        self.assertEqual(rollback["task_definition"], TASK + "1")
        self.assertEqual(rollback["digest"], IMAGES[BASE])
        self.assertEqual(self.dispatch("rollback"), rollback)
        self.assertEqual(self.ecs.deployment_id, 3)  # Asking again deployed nothing.

    def test_promote_previous_can_only_select_the_previous_confirmed_digest(self):
        previous = self.promote()
        self.dispatch("confirm")
        self.promote(THIRD, 3)
        self.dispatch("confirm", 3)
        restored = self.dispatch("promote_previous", 4)
        self.assertEqual(restored["digest"], IMAGES[NEXT])
        self.assertEqual(restored["task_definition"], previous["task_definition"])

    def test_approved_settings_apply_with_the_same_api_digest_and_rollback_restores_settings(self):
        revision = self.prepare_settings()
        self.assertEqual(self.promote_settings(revision)["task_definition"], revision)
        self.assertEqual(self.ecs.current, revision)
        self.assertEqual(len(self.ecs.definitions), 2)
        self.ecs.rollout = "IN_PROGRESS"
        self.assertEqual(self.dispatch("rollback")["phase"], "rolling_back")
        self.assertEqual(self.ecs.current, TASK + "1")
        self.ecs.rollout = "COMPLETED"
        self.assertEqual(self.dispatch("rollback")["phase"], "rolled_back")
        sidecar = self.ecs.definitions[self.ecs.current]["taskDefinition"]["containerDefinitions"][1]
        self.assertEqual(sidecar["image"], f"example/zero@{IMAGES[BASE]}")

    def test_confirmed_settings_only_change_can_restore_the_previous_exact_definition(self):
        revision = self.prepare_settings()
        self.promote_settings(revision)
        self.dispatch("confirm")
        previous = self.dispatch("promote_previous", 3)
        self.assertEqual(previous["task_definition"], TASK + "1")
        self.assertEqual(previous["digest"], IMAGES[BASE])

    def test_settings_require_owner_registration_and_the_matching_stage_digest(self):
        revision = self.prepare_settings(approved=False)
        with self.assertRaisesRegex(ValueError, "owner-approved"):
            self.promote_settings(revision)
        revision = self.prepare_settings(NEXT)
        response = self.ecs.definitions[revision]
        with self.assertRaisesRegex(ValueError, "staging-tested API image"):
            self.promote_settings(revision)
        response["taskDefinition"]["containerDefinitions"][0]["image"] = f"{REPO}@{IMAGES[BASE]}"
        with self.assertRaisesRegex(ValueError, "FamilyCommit"):
            self.promote_settings(revision)
        self.assertEqual(self.ecs.updated, [])

    def test_settings_cannot_promote_wrong_revision_identity_or_retired_definition(self):
        revision = self.prepare_settings()
        with self.assertRaisesRegex(ValueError, "outside the production"):
            self.promote_settings(revision.replace("family-prod:", "unrelated:"))
        definition = self.ecs.definitions[revision]["taskDefinition"]
        definition["taskDefinitionArn"] = TASK + "1"
        with self.assertRaisesRegex(ValueError, "exact active task revision"):
            self.promote_settings(revision)
        definition["taskDefinitionArn"] = revision
        definition["status"] = "INACTIVE"
        with self.assertRaisesRegex(ValueError, "exact active task revision"):
            self.promote_settings(revision)
        definition["status"] = "ACTIVE"
        definition["taskRoleArn"] = ROLE + "-unrelated"
        with self.assertRaisesRegex(ValueError, "production Family roles"):
            self.promote_settings(revision)
        self.assertEqual(self.ecs.updated, [])

    def test_a_lost_settings_response_is_rolled_back_and_promoted_by_a_new_run(self):
        revision = self.prepare_settings()
        self.ecs.lost_response = True
        with self.assertRaises(TimeoutError):
            self.promote_settings(revision)
        self.assertEqual(self.journal.items["family-prod"]["target"], revision)
        self.ecs.lost_response = False
        with self.assertRaisesRegex(ValueError, "same run cannot change"):
            self.promote_settings(TASK + "13")
        with self.assertRaisesRegex(ValueError, "Request rollback with this run number"):
            self.promote_settings(revision)
        self.assertEqual(self.ecs.updated, [revision])
        self.assertEqual(self.dispatch("rollback")["phase"], "rolled_back")
        self.assertEqual(self.promote_settings(revision, run=3)["phase"], "submitted")

    def test_retry_does_not_resubmit_a_failed_arn_after_ecs_restores_the_baseline(self):
        revision = self.prepare_settings()
        self.ecs.lost_response = True
        with self.assertRaises(TimeoutError):
            self.promote_settings(revision)
        self.ecs.current = TASK + "1"  # ECS circuit breaker restored the baseline.
        self.ecs.lost_response = False
        with self.assertRaisesRegex(ValueError, "ECS submission is uncertain"):
            self.promote_settings(revision)
        self.assertEqual(self.ecs.updated, [revision])
        self.assertEqual(self.dispatch("rollback")["phase"], "rolled_back")
        self.assertEqual(self.ecs.updated, [revision, TASK + "1"])

    def test_retry_rechecks_approval_before_the_first_ecs_update(self):
        revision = self.prepare_settings()
        self.journal.fail_on_phase = "submitting"
        with self.assertRaises(TimeoutError):
            self.promote_settings(revision)
        self.assertEqual(self.journal.items["family-prod"]["phase"], "prepared")
        self.journal.fail_on_phase = None
        self.ecs.definitions[revision]["tags"].pop()
        with self.assertRaisesRegex(ValueError, "owner-approved"):
            self.promote_settings(revision)
        self.assertEqual(self.ecs.updated, [])

    def test_first_update_checks_approval_and_receipt_after_recording_intent(self):
        for changed in ("approval", "receipt"):
            with self.subTest(changed=changed):
                self.setUp()
                revision = self.prepare_settings()
                put = self.journal.put_item

                def record_and_change_proof(*, Item, **condition):
                    put(Item=Item, **condition)
                    if Item["phase"] == "submitting":
                        if changed == "approval":
                            self.ecs.definitions[revision]["tags"].pop()
                        else:
                            self.tested.items[BASE]["digest"] = IMAGES[NEXT]

                with patch.object(self.journal, "put_item", side_effect=record_and_change_proof):
                    with self.assertRaisesRegex(ValueError, "owner-approved|no successful staging smoke"):
                        self.promote_settings(revision)
                self.assertEqual(self.ecs.updated, [])

    def test_unreviewed_revision_with_the_same_digest_is_not_a_rollback_baseline(self):
        revision = self.prepare_settings()
        self.ecs.current = revision
        with self.assertRaisesRegex(ValueError, "last confirmed Family release"):
            self.promote()
        self.assertEqual(self.ecs.updated, [])

    def test_bootstrap_is_previous_after_the_first_promotion_is_confirmed(self):
        self.promote()
        self.dispatch("confirm")
        self.assertEqual(self.dispatch("promote_previous", 3)["digest"], IMAGES[BASE])

    def test_rollback_stays_pending_until_the_original_revision_is_healthy(self):
        self.promote()
        self.ecs.rollout = "IN_PROGRESS"
        pending = self.dispatch("rollback")
        self.assertEqual(pending["phase"], "rolling_back")
        self.assertEqual(self.journal.items["family-prod"]["phase"], "rolling_back")
        self.ecs.current = TASK + "2"  # ECS fell back to the candidate.
        self.ecs.rollout = "COMPLETED"
        result = self.dispatch("rollback")
        self.assertEqual(result["phase"], "rolled_back")
        self.assertEqual(self.ecs.updated, [TASK + "2", TASK + "1", TASK + "1"])

    def test_a_stopped_or_wrong_role_service_cannot_be_started_by_the_deployer(self):
        self.ecs.desired = 0
        with self.assertRaisesRegex(ValueError, "one desired task"):
            self.promote()
        self.ecs.desired = 1
        self.ecs.definitions[self.ecs.current]["taskDefinition"]["executionRoleArn"] = ROLE
        with self.assertRaisesRegex(ValueError, "production Family roles"):
            self.promote()
        self.assertEqual(self.ecs.updated, [])

    def test_no_task_or_role_or_service_overrides_in_the_workflow_request(self):
        with self.assertRaisesRegex(ValueError, "Unexpected fields"):
            self.dispatch("promote", commit=NEXT, digest=IMAGES[NEXT], desiredCount=2)
        self.assertEqual(self.ecs.updated, [])


if __name__ == "__main__":
    unittest.main()
