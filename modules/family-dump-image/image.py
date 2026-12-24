"""Gives production's nightly copy the program of the newest release that was tried, once that program has looked at the database.

The program that makes the copy refuses a database with tables it doesn't know, and a release that went back leaves its tables. So after each
release of the API, whatever became of it, a workflow asks here for the copy's program of the same commit:
  start    takes the task as dolphin-labs' stack last made it, registers it with the new image, and runs that once with `check`, which only looks
  finish   asked until the check has ended: only a good one gives the schedule the new task. Then one copy is started at once, at most one a day
           this way, since the last night's may have been refused by the older program
  look     twice a day by itself: does the schedule still have the task it was given here, and has the stack made no newer one since? An alarm tells
           if not, or if nobody looked
It never goes back: an older program would refuse what a newer release has left in the database. If something else has given the schedule another
task (the stack made it anew, or was applied late), the next question of any release puts the right one back, looked at again first. While the schedule is off it touches nothing and
connects to nothing: somebody may be restoring. Each step is noted before the next, so that asking again goes on where an answer got lost. This
is a function of its own so that no fault here holds up a release (modules/family-api-release)."""

import copy
import json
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
# What else Describe answers: about the revision, nothing of the stack's.
TASK_ANSWERS = {
    "taskDefinitionArn", "revision", "status", "requiresAttributes", "compatibilities", "registeredAt", "registeredBy", "deregisteredAt",
}
# What an update of a schedule takes of what a look at it answers. Whatever is left out would be reset.
SCHEDULE_FIELDS = {
    "Name", "GroupName", "ScheduleExpression", "ScheduleExpressionTimezone", "StartDate", "EndDate", "Description", "State",
    "KmsKeyArn", "Target", "FlexibleTimeWindow", "ActionAfterCompletion",
}
SCHEDULE_ANSWERS = {"Arn", "CreationDate", "LastModificationDate", "ResponseMetadata"}
OFF = "the schedule is off"
DAY = 86400
KNOWN = 600  # seconds after which ECS knows a task it has just started, whatever the delay


def fits(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def only(kept, dropped, found):
    """What may be sent back. A field that is neither is a setting that this would lose without a word."""
    strange = sorted(key for key, value in found.items() if value and key not in kept | dropped)
    if strange:
        raise ValueError(f"Not known here, and would be lost: {', '.join(strange)}")
    return copy.deepcopy({key: value for key, value in found.items() if key in kept})


def check_event(event):
    if not isinstance(event, dict) or event.get("action") not in ("start", "finish", "look"):
        raise ValueError("Expected start, finish or look")
    if event["action"] == "look":
        if event.keys() != {"action"}:
            raise ValueError("A look takes nothing else")
        return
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
        if event["action"] == "look":
            return self.look(now)
        run = event["run_number"]
        if now and run < now["run_number"]:
            if self.strayed(now):
                raise ValueError("The nightly copy is not as it was last set up. Start a new run for the newest release: an old one can't put it right")
            return {"answer": "kept", "why": "a newer run was here"}
        if event["action"] == "finish":
            if not now or run != now["run_number"]:
                raise ValueError("This run has started nothing")
            return self.finish(now)
        if now and run == now["run_number"]:
            if [event["commit"], event["digest"]] != now["asked"]:
                raise ValueError("The same run cannot change its image")
            if now["phase"] == "prepared":
                return self.check(now)
            return self.start(event, now) if now["phase"] == "set" and self.strayed(now) else self.answer(now)
        return self.start(event, now)

    def strayed(self, now):
        """Whether the schedule has another task than the last one it was given here, or the stack has made a newer one since."""
        given = (now or {}).get("given")
        if not given:  # before the first there may be no schedule either
            return False
        has = self.schedule()["Target"]["EcsParameters"]["TaskDefinitionArn"]
        # it may just have been given the next one, which isn't noted yet
        if has != given["target"] and not (now["phase"] == "passed" and has == now["target"]):
            return True
        # what it was given, or is just being given, may lack what the stack has changed since: also if one was made here from that and failed
        return self.stack(self.newest()["taskDefinitionArn"], now) > (now["stack"] if has == now["target"] else given["stack"])

    @staticmethod
    def stack(arn, now):
        """The number of the stack's own revision that this one has its settings from: itself, unless it was made here."""
        for made in (now, (now or {}).get("given")):
            if made and arn == made["target"]:
                return int(made["stack"])
        return int(arn.rsplit(":", 1)[1])

    def look(self, now):
        strayed = self.strayed(now)
        # CloudWatch reads the metric from the printed line (embedded metric format).
        print(json.dumps({
            "_aws": {"Timestamp": int(self.clock() * 1000), "CloudWatchMetrics": [{
                "Namespace": "Family/Backup", "Dimensions": [["Schedule"]], "Metrics": [{"Name": "ScheduleStrayed"}]}]},
            "Schedule": NAME, "ScheduleStrayed": int(strayed)}))
        return {"answer": "strayed" if strayed else "fine"}

    def start(self, event, now):
        commit, digest = event["commit"], event["digest"]
        proved = self.proof(commit, digest)
        schedule = self.schedule()
        # An earlier run gave the schedule its task, and its answer or its note got lost. That is noted first: else an older program than the
        # one in the schedule would pass for a newer one below, and this run's entry would write over the only trace of it.
        if now and now["phase"] == "passed" and schedule["Target"]["EcsParameters"]["TaskDefinitionArn"] == now["target"]:
            self.finish(now)
        accepted = (now or {}).get("accepted_stage_run", 0)
        if proved < accepted:
            if not self.strayed(now):
                return {"answer": "kept", "why": "a newer release's program is in use"}
            commit, digest = now["given"]["commit"], now["given"]["digest"]  # that one goes back into the schedule, not the one asked for
            proved = self.proof(commit, digest)
        if schedule.get("State") != "ENABLED":
            return {"answer": "off", "why": OFF}
        before = schedule["Target"]["EcsParameters"]["TaskDefinitionArn"]
        # The newest and not the schedule's own: the stack registers a changed setting and leaves the schedule to this function.
        definition = self.newest()
        config = only(TASK_FIELDS, TASK_ANSWERS, definition)
        image = f"{self.repository}@{digest}"
        target = definition["taskDefinitionArn"]
        stack = self.stack(target, now)
        if config["containerDefinitions"][0]["image"] != image:
            config["containerDefinitions"][0]["image"] = image
            target = self.ecs.register_task_definition(**config, tags=[
                {"key": "ReleaseBroker", "value": "family-prod-dump-image"}, {"key": "FamilyCommit", "value": commit},
            ])["taskDefinition"]["taskDefinitionArn"]
            self.revision(target)
        record = {
            "name": NAME, "run_number": event["run_number"], "asked": [event["commit"], event["digest"]], "commit": commit, "digest": digest, "stage_run": proved,
            "accepted_stage_run": accepted, "copied": (now or {}).get("copied", 0), "given": (now or {}).get("given"), "before": before, "target": target, "stack": stack, "version": (now or {}).get("version", 0),
        }
        self.save(record, "prepared")
        return self.check(record)

    def proof(self, commit, digest):
        """The staging run that proved the API of this commit. They only grow, and follow main. The image's own may be built again, late."""
        proof, api = (self.tested.get_item(Key={"commit": key}, ConsistentRead=True).get("Item", {}) for key in (f"dump/{commit}", commit))
        if proof.get("digest") != digest or not fits(NUMBER, api.get("stage_run_id")):
            raise ValueError("This image has not been proved on staging, or its API has not")
        found = self.ecr.batch_get_image(repositoryName="family-prod/dump", imageIds=[{"imageDigest": digest}])
        if found.get("failures") or {image["imageId"]["imageDigest"] for image in found.get("images", [])} != {digest}:
            raise ValueError("The image is not in production's repository")
        return int(api["stage_run_id"])

    def schedule(self):
        schedule = self.scheduler.get_schedule(GroupName=NAME, Name=NAME)
        self.revision(schedule["Target"]["EcsParameters"]["TaskDefinitionArn"])
        return only(SCHEDULE_FIELDS, SCHEDULE_ANSWERS, schedule)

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

    def run(self, schedule, record, what, **more):
        network = schedule["Target"]["EcsParameters"]["NetworkConfiguration"]["awsvpcConfiguration"]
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
        schedule = self.schedule()
        if schedule.get("State") != "ENABLED":
            return {"answer": "off", "why": OFF}
        task = self.run(schedule, record, "check", overrides={"containerOverrides": [{"name": CONTAINER, "command": CHECK}]})
        record.update(task=task, started=int(self.clock()))
        return self.save(record, "checking")

    def finish(self, record):
        if record["phase"] == "prepared":
            raise ValueError("The check has not been started. Ask for the start again.")
        if record["phase"] == "checking":
            tasks = self.ecs.describe_tasks(cluster=CLUSTER, tasks=[record["task"]]).get("tasks", [])
            if tasks[0].get("lastStatus") != "STOPPED" if tasks else self.clock() - int(record["started"]) < KNOWN:
                return self.answer(record)
            codes = [c.get("exitCode") for c in tasks[0].get("containers", []) if c.get("name") == CONTAINER] if tasks else []
            # a failure: ended otherwise, never begun, or so long ago that ECS has forgotten it
            self.save(record, "passed" if codes == [0] else "failed")
        if record["phase"] == "passed":
            self.give(record)
        if record["phase"] == "copying":
            self.copy_now(record)
        return self.answer(record)

    def give(self, record):
        schedule = self.schedule()
        parameters = schedule["Target"]["EcsParameters"]
        if parameters["TaskDefinitionArn"] not in (record["before"], record["target"]):
            raise ValueError("The schedule was given another task meanwhile")
        if parameters["TaskDefinitionArn"] != record["target"]:
            parameters["TaskDefinitionArn"] = record["target"]
            self.scheduler.update_schedule(**schedule)
        record["accepted_stage_run"] = record["stage_run"]
        record["given"] = {key: record[key] for key in ("target", "stack", "commit", "digest")}
        if self.clock() - int(record["copied"]) < DAY:
            record["copy"] = "one was started today already"
            self.save(record, "set")
        else:  # it counts from here on, whatever comes of it: never two a day
            record["copied"] = int(self.clock())
            self.save(record, "copying")

    def copy_now(self, record):
        """The task as the schedule starts it. The schedule has its new image whatever becomes of this, so nothing here is an error."""
        try:
            schedule = self.schedule()
            if schedule.get("State") != "ENABLED":
                record["copy"] = OFF
            else:
                self.run(schedule, record, "copy")
                record["copy"] = "started"
        except Exception as error:  # noqa: BLE001
            print(f"no copy was started now: {type(error).__name__}")
            record["copy"] = "not started"
        self.save(record, "set")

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
        phase = record["phase"]
        said = {"answer": phase if phase in ("set", "failed") else "checking", "commit": record["commit"]}
        return {**said, "copy": record["copy"]} if phase == "set" else said


def handler(event, context):
    import boto3
    from botocore.config import Config

    once = Config(retries={"total_max_attempts": 1})  # the journal and the token say what an unheard answer was
    table = boto3.resource("dynamodb").Table
    return Image(boto3.client("ecr"), boto3.client("ecs", config=once), boto3.client("scheduler"),
                 table(os.environ["JOURNAL"]), table(os.environ["STAGE_TESTED"]), os.environ["ACCOUNT"], os.environ["AWS_REGION"]).dispatch(event)
