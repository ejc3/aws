import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from release import Release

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

    def get_item(self, *, Key, ConsistentRead):
        assert ConsistentRead
        return {"Item": copy.deepcopy(self.items.get(next(iter(Key.values())), {}))}

    def put_item(self, *, Item):
        self.items[Item["service"]] = copy.deepcopy(Item)


class Ecr:
    def __init__(self):
        self.images = IMAGES.copy()

    def batch_get_image(self, *, repositoryName, imageIds):
        assert repositoryName == "family-prod/api"
        digest = imageIds[0]["imageDigest"]
        if digest not in self.images.values():
            return {"images": [], "failures": [{"failureCode": "ImageNotFound"}]}
        return {"images": [{"imageId": {"imageDigest": digest}}]}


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
        self.rollout = "COMPLETED"
        self.updated = []
        self.lost_response = False

    def describe_services(self, *, cluster, services):
        assert cluster == "family-prod" and services == ["family-prod"]
        return {
            "services": [{
                "serviceArn": SERVICE,
                "taskDefinition": self.current,
                "status": "ACTIVE",
                "desiredCount": self.desired,
                "runningCount": self.desired,
                "deployments": [{
                    "status": "PRIMARY",
                    "taskDefinition": self.current,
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
        self.definitions[revision] = {"taskDefinition": definition, "tags": tags}
        return {"taskDefinition": {"taskDefinitionArn": revision}}

    def update_service(self, *, cluster, service, taskDefinition):
        assert cluster == service == "family-prod"
        self.updated.append(taskDefinition)
        self.current = taskDefinition
        if self.lost_response:
            raise TimeoutError("response lost after the service changed")
        return {"service": {"taskDefinition": taskDefinition}}


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.ecr = Ecr()
        self.ecs = Ecs()
        self.journal = Table()
        self.tested = Table({
            commit: {"commit": commit, "digest": digest, "stage_run_id": str(i)}
            for i, (commit, digest) in enumerate(IMAGES.items(), 1)
        })
        self.dispatch("confirm_bootstrap", 1)

    def dispatch(self, action, run=2, **fields):
        # Create a fresh handler instance for every request. Only AWS state survives.
        return Release(self.ecr, self.ecs, self.journal, self.tested, "family-prod/api", REPO, SERVICE).dispatch({
            "action": action,
            "run_number": run,
            **fields,
        })

    def promote(self, commit=NEXT, run=2):
        return self.dispatch("promote", run, commit=commit, digest=IMAGES[commit])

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
            self.dispatch("confirm_bootstrap", 1)
        self.assertEqual(self.ecs.updated, [])

    def test_a_wrong_tag_does_not_block_a_digest_uploaded_under_another_tag(self):
        self.ecr.images[NEXT] = IMAGES[THIRD]
        self.ecr.images["candidate"] = IMAGES[NEXT]
        self.assertEqual(self.promote()["digest"], IMAGES[NEXT])

    def test_retry_reconciles_a_lost_response_without_registering_or_updating_again(self):
        self.ecs.lost_response = True
        with self.assertRaises(TimeoutError):
            self.promote()
        self.assertEqual(self.journal.items["family-prod"]["phase"], "prepared")
        self.ecs.lost_response = False
        result = self.promote()
        self.assertEqual(result["phase"], "submitted")
        self.assertEqual(len(self.ecs.definitions), 2)
        self.assertEqual(self.ecs.updated, [TASK + "2"])

    def test_same_run_cannot_change_candidate_and_later_run_cannot_steal_pending_release(self):
        self.promote()
        with self.assertRaisesRegex(ValueError, "same run cannot change"):
            self.promote(THIRD)
        with self.assertRaisesRegex(ValueError, "previous workflow run first"):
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
        self.assertEqual(self.ecs.updated, [TASK + "2", TASK + "1"])

    def test_promote_previous_can_only_select_the_previous_confirmed_digest(self):
        self.promote()
        self.dispatch("confirm")
        self.promote(THIRD, 3)
        self.dispatch("confirm", 3)
        self.assertEqual(self.dispatch("promote_previous", 4)["digest"], IMAGES[NEXT])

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
