"""Gives production's nightly copy the program of the release that is live, once that program has looked at the database.

The program that makes the copy refuses a database with tables it doesn't know. So after each release of the API, whatever became of it, its
workflow asks here for the copy's program of the same commit:
  start    takes the task as dolphin-labs' stack last made it, registers it with the new image, and runs that once with `check`, which only looks
  finish   asked until the check has ended: only a good one gives the schedule the new task. Then one copy is made at once, at most one a day this
           way, since the last night's may have been refused by the older program
It never goes back: an older program would refuse what a newer release has left in the database. This is a function of its own so that no
fault here holds up a release (modules/family-api-release)."""

import copy
import os
import re
import time

NAME = "family-prod-dump"  # the schedule, its group, its task and the role that writes the copy; dolphin-labs apps/family/infra/modules/app/dump.tf
CLUSTER = "family-prod"
CONTAINER = "dump"
CHECK = ["node", "apps/family/server/src/dump.ts", "check"]
COMMIT, DIGEST, NUMBER = re.compile(r"[0-9a-f]{40}"), re.compile(r"sha256:[0-9a-f]{64}"), re.compile(r"[1-9][0-9]{0,18}")
# What Register takes of what Describe answers.
TASK_FIELDS = {
    "family", "taskRoleArn", "executionRoleArn", "networkMode", "containerDefinitions", "volumes", "placementConstraints",
    "requiresCompatibilities", "cpu", "memory", "ephemeralStorage", "runtimePlatform",
}
# What an update of a schedule takes of what a look at it answers. Whatever is left out would be reset.
SCHEDULE_FIELDS = {
    "Name", "GroupName", "ScheduleExpression", "ScheduleExpressionTimezone", "StartDate", "EndDate", "Description", "State",
    "KmsKeyArn", "Target", "FlexibleTimeWindow", "ActionAfterCompletion",
}


DAY = 86400
KNOWN = 600  # seconds after which ECS knows a task it has just started, whatever the delay


def fits(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def check_event(event):
    if not isinstance(event, dict) or event.get("action") not in ("start", "finish"):
        raise ValueError("Expected start or finish")
    fields = {"action", "run_number"} | ({"commit", "digest"} if event["action"] == "start" else set())
    if event.keys() != fields:
        raise ValueError("Unexpected fields for this action")
    if event["action"] == "start" and not (fits(COMMIT, event["commit"]) and fits(DIGEST, event["digest"])):
        raise ValueError("A start needs a full commit and a SHA-256 image digest")
    if type(event["run_number"]) is not int or not 0 < event["run_number"] < 2**63:
        raise ValueError("Expected a positive workflow run number")


class Image:
    def __init__(self, ecr, ecs, scheduler, journal, tested, account, region, clock=time.time):
        self.clock = clock
        self.ecr, self.ecs, self.scheduler, self.journal, self.tested = ecr, ecs, scheduler, journal, tested
        self.repository = f"{account}.dkr.ecr.{region}.amazonaws.com/family-prod/dump"
        self.definitions = f"arn:aws:ecs:{region}:{account}:task-definition/{NAME}:"
        self.writer = f"arn:aws:iam::{account}:role/{NAME}"
        self.execution = f"arn:aws:iam::{account}:role/{NAME}-execution"

    def dispatch(self, event):
        check_event(event)
        now = self.journal.get_item(Key={"name": NAME}, ConsistentRead=True).get("Item")
        run = event["run_number"]
        if now and run < now["run_number"]:
            return {"answer": "kept", "why": "a newer run was here"}
        if event["action"] == "finish":
            if not now or run != now["run_number"]:
                raise ValueError("This run has started nothing")
            return self.finish(now)
        if now and run == now["run_number"]:
            if (event["commit"], event["digest"]) != (now["commit"], now["digest"]):
                raise ValueError("The same run cannot change its image")
            return self.check(now) if now["phase"] == "prepared" else self.answer(now)
        return self.start(event, now)

    def start(self, event, now):
        commit, digest = event["commit"], event["digest"]
        proved = self.proof(commit, digest)
        accepted = (now or {}).get("accepted_stage_run", 0)
        if proved < accepted:
            return {"answer": "kept", "why": "a newer release's program is in use"}
        before = self.schedule()["Target"]["EcsParameters"]["TaskDefinitionArn"]
        # The newest and not the schedule's own: the stack registers a changed setting and leaves the schedule to this function.
        definition = self.newest()
        config = copy.deepcopy({key: value for key, value in definition.items() if key in TASK_FIELDS})
        image = f"{self.repository}@{digest}"
        target = definition["taskDefinitionArn"]
        if config["containerDefinitions"][0]["image"] != image:
            config["containerDefinitions"][0]["image"] = image
            target = self.ecs.register_task_definition(**config, tags=[
                {"key": "ReleaseBroker", "value": "family-prod-dump-image"}, {"key": "FamilyCommit", "value": commit},
            ])["taskDefinition"]["taskDefinitionArn"]
            self.revision(target)
        record = {
            "name": NAME, "run_number": event["run_number"], "commit": commit, "digest": digest, "stage_run": proved,
            "accepted_stage_run": accepted, "copied": (now or {}).get("copied", 0), "before": before, "target": target, "version": (now or {}).get("version", 0),
        }
        self.save(record, "prepared")
        return self.check(record)

    def proof(self, commit, digest):
        """The staging run that proved this image, by its number: they only grow."""
        proof = self.tested.get_item(Key={"commit": f"dump/{commit}"}, ConsistentRead=True).get("Item", {})
        if proof.get("digest") != digest or not fits(NUMBER, proof.get("stage_run_id")):
            raise ValueError("This image has not been proved on staging")
        found = self.ecr.batch_get_image(repositoryName="family-prod/dump", imageIds=[{"imageDigest": digest}])
        if found.get("failures") or {image["imageId"]["imageDigest"] for image in found.get("images", [])} != {digest}:
            raise ValueError("The image is not in production's repository")
        return int(proof["stage_run_id"])

    def schedule(self):
        schedule = self.scheduler.get_schedule(GroupName=NAME, Name=NAME)
        self.revision(schedule["Target"]["EcsParameters"]["TaskDefinitionArn"])
        return {key: value for key, value in schedule.items() if key in SCHEDULE_FIELDS}

    def revision(self, arn):
        if not isinstance(arn, str) or not arn.startswith(self.definitions) or not fits(NUMBER, arn.removeprefix(self.definitions)):
            raise ValueError("Not an exact revision of the copy's own task")

    def newest(self):
        definition = self.ecs.describe_task_definition(taskDefinition=NAME)["taskDefinition"]
        self.revision(definition.get("taskDefinitionArn"))
        containers = definition.get("containerDefinitions", [])
        if (definition.get("status") != "ACTIVE" or definition.get("family") != NAME
                or definition.get("taskRoleArn") != self.writer or definition.get("executionRoleArn") != self.execution
                or [c.get("name") for c in containers] != [CONTAINER]):
            raise ValueError("The copy's task is not as it was reviewed")
        name, _, digest = containers[0]["image"].partition("@")
        if name != self.repository or not fits(DIGEST, digest):
            raise ValueError("The copy's image is not pinned in production's repository")
        return definition

    def run(self, record, what, **more):
        network = self.schedule()["Target"]["EcsParameters"]["NetworkConfiguration"]["awsvpcConfiguration"]
        ran = self.ecs.run_task(
            cluster=CLUSTER, taskDefinition=record["target"], launchType="FARGATE", count=1, enableExecuteCommand=False,
            startedBy="family-prod-dump-image", clientToken=f"dump-{what}-{int(record['run_number'])}-{int(record['version'])}",
            networkConfiguration={"awsvpcConfiguration": {
                "subnets": network["Subnets"], "securityGroups": network["SecurityGroups"], "assignPublicIp": network.get("AssignPublicIp", "DISABLED"),
            }}, **more,
        )
        if ran.get("failures") or len(ran.get("tasks", [])) != 1:
            raise RuntimeError(f"ECS did not start the {what}. Ask again with the same run.")
        return ran["tasks"][0]["taskArn"]

    def check(self, record):
        task = self.run(record, "check", overrides={"containerOverrides": [{"name": CONTAINER, "command": CHECK}]})
        record.update(task=task, started=int(self.clock()))
        return self.save(record, "checking")

    def finish(self, record):
        if record["phase"] == "prepared":
            raise ValueError("The check has not been started. Ask for the start again.")
        if record["phase"] != "checking":
            return self.answer(record)
        tasks = self.ecs.describe_tasks(cluster=CLUSTER, tasks=[record["task"]]).get("tasks", [])
        if tasks[0].get("lastStatus") != "STOPPED" if tasks else self.clock() - int(record["started"]) < KNOWN:
            return self.answer(record)
        codes = [c.get("exitCode") for c in tasks[0].get("containers", []) if c.get("name") == CONTAINER] if tasks else []
        if codes != [0]:  # ended otherwise, never begun, or so long ago that ECS has forgotten it
            return self.save(record, "failed")
        schedule = self.schedule()
        parameters = schedule["Target"]["EcsParameters"]
        if parameters["TaskDefinitionArn"] not in (record["before"], record["target"]):
            raise ValueError("The schedule was given another task meanwhile")
        if parameters["TaskDefinitionArn"] != record["target"]:
            parameters["TaskDefinitionArn"] = record["target"]
            self.scheduler.update_schedule(**schedule)
        record["accepted_stage_run"] = record["stage_run"]
        answer = self.save(record, "set")
        return {**answer, "copy": self.copy_now(record)}

    def copy_now(self, record):
        """The task as the schedule starts it. The schedule has its new image whatever becomes of this, so nothing here is an error."""
        if self.clock() - int(record["copied"]) < DAY:
            return "made today already"
        try:
            self.run(record, "copy")
            record["copied"] = int(self.clock())
            self.save(record, "set")
            return "started"
        except Exception as error:  # noqa: BLE001
            print(f"no copy was started now: {type(error).__name__}")
            return "not started"

    def save(self, record, phase):
        record["phase"] = phase
        read = record["version"]
        record["version"] = read + 1
        # Only over the entry that this call has read.
        self.journal.put_item(Item=record, **({
            "ConditionExpression": "#version = :read", "ExpressionAttributeNames": {"#version": "version"}, "ExpressionAttributeValues": {":read": read},
        } if read else {"ConditionExpression": "attribute_not_exists(#name)", "ExpressionAttributeNames": {"#name": "name"}}))
        return self.answer(record)

    @staticmethod
    def answer(record):
        return {"answer": {"prepared": "checking"}.get(record["phase"], record["phase"]), "commit": record["commit"]}


def handler(event, context):
    import boto3
    from botocore.config import Config

    once = Config(retries={"total_max_attempts": 1})  # the journal and the token say what an unheard answer was
    table = boto3.resource("dynamodb").Table
    return Image(boto3.client("ecr"), boto3.client("ecs", config=once), boto3.client("scheduler"),
                 table(os.environ["JOURNAL"]), table(os.environ["STAGE_TESTED"]), os.environ["ACCOUNT"], os.environ["AWS_REGION"]).dispatch(event)
