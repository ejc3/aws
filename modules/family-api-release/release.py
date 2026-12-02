"""Release only a Family API digest proved by staging's outside smoke."""

import copy
import os
import re

FAMILY = "family-prod"
VALID_COMMIT = re.compile(r"[0-9a-f]{40}")
VALID_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
VALID_RUN_ID = re.compile(r"[1-9][0-9]*")
# Register accepts these fields from Describe. Discard status, revision, and other
# response metadata. Only the API image changes; the other containers stay pinned.
TASK_FIELDS = {
    "family", "taskRoleArn", "executionRoleArn", "networkMode", "containerDefinitions",
    "volumes", "placementConstraints", "requiresCompatibilities", "cpu", "memory",
    "pidMode", "ipcMode", "proxyConfiguration", "inferenceAccelerators",
    "ephemeralStorage", "runtimePlatform", "enableFaultInjection",
}


def is_commit(value):
    return isinstance(value, str) and VALID_COMMIT.fullmatch(value)


def is_digest(value):
    return isinstance(value, str) and VALID_DIGEST.fullmatch(value)


def check_event(event):
    if not isinstance(event, dict):
        raise ValueError("Expected a release action")
    action = event.get("action")
    fields = {"action", "run_number"}
    if action == "promote":
        fields |= {"commit", "digest"}
        if not is_commit(event.get("commit")) or not is_digest(event.get("digest")):
            raise ValueError("Promotion requires a full commit and SHA-256 image digest")
    elif action not in ("promote_previous", "confirm_bootstrap", "confirm", "rollback"):
        raise ValueError("Unknown Family production release action")
    if event.keys() != fields:
        raise ValueError("Unexpected fields for this release action")
    run = event["run_number"]
    if type(run) is not int or not 0 < run < 2**63:
        raise ValueError("Expected a positive GitHub workflow run number")


class Release:
    def __init__(self, ecr, ecs, journal, tested, repository_name, repository_uri, service_arn):
        self.ecr = ecr
        self.ecs = ecs
        self.journal = journal
        self.tested = tested
        self.repository_name = repository_name
        self.repository_uri = repository_uri
        self.service_arn = service_arn
        parts = service_arn.split(":")
        self.task_prefix = ":".join(parts[:5]) + f":task-definition/{FAMILY}:"
        role_prefix = f"arn:aws:iam::{parts[4]}:role/{FAMILY}-task"
        self.task_role = role_prefix
        self.execution_role = f"{role_prefix}-execution"

    def dispatch(self, event):
        check_event(event)
        # Invocation is serialized by the function's reserved concurrency. Persist
        # the task revision before any update that can change the running service.
        current = self.journal.get_item(Key={"service": FAMILY}, ConsistentRead=True).get("Item", {})
        run = event["run_number"]
        if run < current.get("run_number", 0):
            raise ValueError("A newer workflow run already owns the Family release")
        if event["action"] == "confirm_bootstrap":
            if not current:
                return self.confirm_bootstrap(event)
            if current["request"] == event:
                return self.result(current)
            raise ValueError("Bootstrap may only be confirmed before the first release")
        if not current:
            raise ValueError("Confirm the staging-tested bootstrap after its production smoke first")
        if event["action"] in ("confirm", "rollback"):
            if run != current.get("run_number"):
                raise ValueError("Only the current workflow run may confirm or roll back")
            return self.finish(current, event["action"])

        if run == current.get("run_number"):
            if any(current["request"].get(key) != value for key, value in event.items()):
                raise ValueError("The same run cannot change its release")
        else:
            if current and current["phase"] not in ("confirmed", "rolled_back"):
                raise ValueError("Complete or roll back the previous workflow run first")
            current = self.prepare(event, current)

        if current["phase"] in ("prepared", "submitted"):
            return self.submit(current)
        return self.result(current)

    def confirm_bootstrap(self, event):
        service = self.service()
        revision = service["taskDefinition"]
        if not self.healthy(service, revision):
            raise ValueError("The bootstrap is not running and healthy")
        response = self.ecs.describe_task_definition(taskDefinition=revision, include=["TAGS"])
        image = self.api_container(response["taskDefinition"])["image"]
        digest = image.removeprefix(f"{self.repository_uri}@")
        commits = [tag["value"] for tag in response.get("tags", []) if tag["key"] == "FamilyCommit"]
        if len(commits) != 1:
            raise ValueError("The starting task must name its staging-tested FamilyCommit")
        self.check_proof(commits[0], digest)
        return self.save({
            "service": FAMILY, "run_number": event["run_number"], "request": event,
            "commit": commits[0], "digest": digest, "target": revision,
            "last_good": {"commit": commits[0], "digest": digest},
        }, "confirmed")

    def prepare(self, event, prior):
        candidate = event
        if event["action"] == "promote_previous":
            candidate = prior.get("previous_good")
            if not candidate:
                raise ValueError("There is no previous confirmed Family release")
        commit, digest = candidate["commit"], candidate["digest"]
        self.check_proof(commit, digest)

        service = self.service()
        baseline = service["taskDefinition"]
        response = self.ecs.describe_task_definition(taskDefinition=baseline, include=["TAGS"])
        definition = response["taskDefinition"]
        image = self.api_container(definition)["image"]
        baseline_digest = image.removeprefix(f"{self.repository_uri}@")
        baseline_commit = prior["last_good"]["commit"]
        if prior["last_good"]["digest"] != baseline_digest:
            raise ValueError("The current task differs from the last confirmed Family release")

        revision = baseline
        if image != f"{self.repository_uri}@{digest}":
            config = copy.deepcopy({key: value for key, value in definition.items() if key in TASK_FIELDS})
            self.api_container(config)["image"] = f"{self.repository_uri}@{digest}"
            revision = self.ecs.register_task_definition(
                **config,
                tags=[
                    {"key": "ReleaseBroker", "value": "family-prod-api-release"},
                    {"key": "FamilyCommit", "value": commit},
                ],
            )["taskDefinition"]["taskDefinitionArn"]
            self.check_task_arn(revision)
        record = {key: prior[key] for key in ("last_good", "previous_good") if key in prior}
        record.update({
            "service": FAMILY, "run_number": event["run_number"], "request": event,
            "commit": commit, "digest": digest, "baseline": baseline,
            "baseline_commit": baseline_commit, "baseline_digest": baseline_digest,
            "target": revision, "phase": "prepared",
        })
        self.journal.put_item(Item=record)
        return record

    def check_proof(self, commit, digest):
        if not is_commit(commit) or not is_digest(digest):
            raise ValueError("Release image is missing a full commit or digest")
        proof = self.tested.get_item(Key={"commit": commit}, ConsistentRead=True).get("Item", {})
        if (proof.get("digest") != digest or not isinstance(proof.get("stage_run_id"), str)
                or not VALID_RUN_ID.fullmatch(proof["stage_run_id"])):
            raise ValueError("The selected digest has no successful staging smoke receipt")
        result = self.ecr.batch_get_image(repositoryName=self.repository_name, imageIds=[{"imageDigest": digest}])
        images = result.get("images", [])
        if result.get("failures") or len(images) != 1 or images[0]["imageId"]["imageDigest"] != digest:
            raise ValueError("The selected digest is absent from the production repository")

    def service(self):
        response = self.ecs.describe_services(cluster=FAMILY, services=[FAMILY])
        services = response.get("services", [])
        if response.get("failures") or len(services) != 1 or services[0].get("serviceArn") != self.service_arn:
            raise ValueError("Expected the production Family service")
        service = services[0]
        if service.get("status") != "ACTIVE" or service.get("desiredCount") != 1:
            raise ValueError("Family production must be active with one desired task")
        self.check_task_arn(service["taskDefinition"])
        return service

    def check_task_arn(self, arn):
        if not arn.startswith(self.task_prefix) or not arn.removeprefix(self.task_prefix).isdigit():
            raise ValueError("Task revision is outside the production Family task family")

    def api_container(self, definition):
        if (definition.get("family") != FAMILY or definition.get("taskRoleArn") != self.task_role
                or definition.get("executionRoleArn") != self.execution_role):
            raise ValueError("Task definition does not use the production Family roles")
        containers = definition["containerDefinitions"]
        api = [container for container in containers if container["name"] == "api"]
        if len(api) != 1:
            raise ValueError("Expected exactly one Family API container")
        for container in containers:
            name, separator, digest = container["image"].partition("@")
            if not name or not separator or not is_digest(digest):
                raise ValueError("Production containers must be digest-pinned")
        if not api[0]["image"].startswith(f"{self.repository_uri}@"):
            raise ValueError("Production API task must pull from Family's production repository")
        return api[0]

    def submit(self, record):
        if record["phase"] == "submitted":
            return self.result(record)
        self.update(record, record["target"])
        return self.save(record, "submitted")

    def finish(self, record, action):
        if action == "rollback":
            if record["phase"] == "rolled_back":
                return self.result(record)
            if record["phase"] == "confirmed":
                raise ValueError("Use a new promote_previous run for a confirmed release")
            if record["phase"] != "rolling_back":
                self.save(record, "rolling_back")
            self.update(record, record["baseline"])
            if self.healthy(self.service(), record["baseline"]):
                return self.save(record, "rolled_back")
            return self.result(record)

        if record["phase"] == "confirmed":
            return self.result(record)
        if record["phase"] != "submitted":
            raise ValueError("Only a submitted release may be confirmed")
        service = self.service()
        if not self.healthy(service, record["target"]):
            raise ValueError("The selected task revision is not running and healthy")
        good = {"commit": record["commit"], "digest": record["digest"]}
        last_good = record.get("last_good")
        if last_good and last_good != good:
            record["previous_good"] = last_good
        record["last_good"] = good
        return self.save(record, "confirmed")

    @staticmethod
    def healthy(service, revision):
        primary = [d for d in service["deployments"] if d["status"] == "PRIMARY"]
        return (service["taskDefinition"] == revision and len(primary) == 1
                and primary[0]["taskDefinition"] == revision
                and primary[0].get("rolloutState") == "COMPLETED" and service["runningCount"] == 1)

    def update(self, record, target):
        service = self.service()
        if service["taskDefinition"] not in (record["baseline"], record["target"]):
            raise ValueError("Another deployment changed Family's service")
        if service["taskDefinition"] == target:
            return
        # An identical UpdateService request without forceNewDeployment is safe
        # after a lost response. The recorded target does not change on retries.
        changed = self.ecs.update_service(cluster=FAMILY, service=FAMILY, taskDefinition=target)["service"]
        if changed.get("taskDefinition") != target:
            raise RuntimeError("ECS did not confirm the requested revision; retry the same run")

    def save(self, record, phase):
        record["phase"] = phase
        self.journal.put_item(Item=record)
        return self.result(record)

    @staticmethod
    def result(record):
        rolling_back = record["phase"] in ("rolling_back", "rolled_back")
        return {
            "run_number": int(record["run_number"]),
            "commit": record["baseline_commit"] if rolling_back else record["commit"],
            "digest": record["baseline_digest"] if rolling_back else record["digest"],
            "phase": record["phase"],
            "task_definition": record["baseline"] if rolling_back else record["target"],
        }


def handler(event, context):
    import boto3

    dynamodb = boto3.resource("dynamodb")
    return Release(
        boto3.client("ecr"), boto3.client("ecs"),
        dynamodb.Table(os.environ["JOURNAL"]), dynamodb.Table(os.environ["STAGE_TESTED"]),
        os.environ["REPOSITORY_NAME"], os.environ["REPOSITORY_URI"], os.environ["SERVICE_ARN"],
    ).dispatch(event)
