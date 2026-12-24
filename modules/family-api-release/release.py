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
    if action in ("promote", "promote_settings", "confirm_bootstrap"):
        fields |= {"commit", "digest"}
        if not is_commit(event.get("commit")) or not is_digest(event.get("digest")):
            raise ValueError("This action requires a full commit and SHA-256 image digest")
        if action == "promote_settings":
            fields.add("task_definition")
    elif action not in ("promote_previous", "confirm", "rollback"):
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

    def status(self):
        """Who owns the release and what was last confirmed, for a workflow deciding what to ask. Changes nothing."""
        record = self.journal.get_item(Key={"service": FAMILY}, ConsistentRead=True).get("Item")
        if not record:
            return {"phase": "none"}
        return {
            "run_number": int(record["run_number"]), "phase": record["phase"],
            "last_good": record["last_good"]["commit"], "previous_good": record.get("previous_good", {}).get("commit"),
        }

    def dispatch(self, event):
        if event == {"action": "status"}:
            return self.status()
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
            if not self.finished(current):
                raise ValueError(f"Complete or roll back workflow run {int(current['run_number'])} first")
            current = self.prepare(event, current)

        if current["phase"] in ("prepared", "submitting"):
            return self.submit(current)
        if current["phase"] in ("rolling_back", "rolled_back"):
            return self.finish(current, "rollback")
        return self.result(current)

    def finished(self, record):
        if record["phase"] != "rolling_back":
            return record["phase"] in ("confirmed", "rolled_back")
        # The restored release can itself be broken, and then this rollback never completes. Once
        # ECS has settled on the deployment it acknowledged, a new run may replace it. Not sooner:
        # if the new run failed, ECS would go back past an unfinished restore to the bad release.
        current = self.primary_deployment(self.service(), record["baseline"])
        return ("rollback_deployment_id" in record and current.get("id") == record["rollback_deployment_id"]
                and current.get("rolloutState") in ("COMPLETED", "FAILED"))

    def confirm_bootstrap(self, event):
        service = self.service()
        revision = service["taskDefinition"]
        if not self.healthy(service, revision):
            raise ValueError("The bootstrap is not running and healthy")
        _, image, tags = self.task_definition(revision)
        digest = image.removeprefix(f"{self.repository_uri}@")
        commit = tags.get("FamilyCommit")
        if (commit, digest) != (event["commit"], event["digest"]):
            raise ValueError("The running task is not the release that was checked")
        self.check_proof(commit, digest)
        return self.save({
            "service": FAMILY, "run_number": event["run_number"], "request": event,
            "commit": commit, "digest": digest, "target": revision,
            "last_good": {"commit": commit, "digest": digest, "task_definition": revision},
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
        last_good = prior["last_good"]
        # Not its health: a confirmed release that breaks later has to be replaceable.
        if baseline != last_good["task_definition"]:
            raise ValueError("The current task differs from the last confirmed Family release")
        baseline_commit, baseline_digest = last_good["commit"], last_good["digest"]
        # Images ship without approval, so a newer one may be live than when these settings were approved.
        if event["action"] == "promote_settings" and (commit, digest) != (baseline_commit, baseline_digest):
            raise ValueError("Settings promotion must keep the last confirmed commit and image")
        revision = baseline
        if event["action"] in ("promote_settings", "promote_previous"):
            # Static settings are registered by the operator, never passed through from CI.
            revision = self.check_target(candidate, settings_approval=event["action"] == "promote_settings")
        elif (commit, digest) != (baseline_commit, baseline_digest):
            definition, _, _ = self.task_definition(baseline)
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
            "target": revision, "version": prior["version"],
        })
        self.save(record, "prepared")
        return record

    def check_target(self, candidate, *, settings_approval):
        revision = candidate["task_definition"]
        _, image, tags = self.task_definition(revision)
        if settings_approval and tags.get("FamilySettingsApproved") != "owner":
            raise ValueError("Settings promotion requires an owner-approved task revision")
        if image != f"{self.repository_uri}@{candidate['digest']}":
            raise ValueError("The task revision does not contain the staging-tested API image")
        if tags.get("FamilyCommit") != candidate["commit"]:
            raise ValueError("The task revision's FamilyCommit does not match the staging receipt")
        return revision

    def check_proof(self, commit, digest):
        if not is_commit(commit) or not is_digest(digest):
            raise ValueError("Release image is missing a full commit or digest")
        proof = self.tested.get_item(Key={"commit": commit}, ConsistentRead=True).get("Item", {})
        if (proof.get("digest") != digest or not isinstance(proof.get("stage_run_id"), str)
                or not VALID_RUN_ID.fullmatch(proof["stage_run_id"])):
            raise ValueError("The selected digest has no successful staging smoke receipt")
        result = self.ecr.batch_get_image(repositoryName=self.repository_name, imageIds=[{"imageDigest": digest}])
        images = result.get("images", [])
        # One digest can carry several tags, and so come back more than once.
        if result.get("failures") or {image["imageId"]["imageDigest"] for image in images} != {digest}:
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
        if (not isinstance(arn, str) or not arn.startswith(self.task_prefix)
                or not VALID_RUN_ID.fullmatch(arn.removeprefix(self.task_prefix))):
            raise ValueError("Task revision is outside the production Family task family")

    def task_definition(self, revision):
        self.check_task_arn(revision)
        response = self.ecs.describe_task_definition(taskDefinition=revision, include=["TAGS"])
        definition = response["taskDefinition"]
        if definition.get("taskDefinitionArn") != revision or definition.get("status") != "ACTIVE":
            raise ValueError("Expected the exact active task revision")
        return definition, self.api_container(definition)["image"], {
            tag["key"]: tag["value"] for tag in response.get("tags", [])
        }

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
        target = record["target"]
        if record["phase"] == "submitting":
            # The earlier request got no answer. Seeing the revision this run registered settles
            # it. Seeing the baseline does not: the write may have been lost, still be landing, or
            # have failed and been reverted. Nor does seeing any other revision, which can have
            # run before. Never send it twice. This run's rollback is the way out.
            service = self.service()
            registered = record["request"]["action"] == "promote" and target != record["baseline"]
            deployment_id = self.primary_deployment(service, target).get("id")
            if not registered or not deployment_id:
                raise ValueError("ECS submission is uncertain. Request rollback with this run number.")
            record["deployment_id"] = deployment_id
        else:
            self.save(record, "submitting")
            try:
                self.service_in(record)
                self.check_proof(record["commit"], record["digest"])
                if record["request"]["action"] == "promote_settings":
                    self.check_target(record["request"], settings_approval=True)
            except Exception:
                # ECS was not asked for anything, so this run may still try again.
                self.save(record, "prepared")
                raise
            record["deployment_id"] = self.request(target)
        return self.save(record, "submitted")

    def finish(self, record, action):
        if action == "rollback":
            if record["phase"] == "confirmed":
                raise ValueError("Use a new promote_previous run for a confirmed release")
            self.service_in(record)
            if record["phase"] != "rolling_back":
                self.save(record, "rolling_back")

            # Reading the baseline is not proof that it will stay: an unanswered candidate may
            # still be landing. Every rollback request asks ECS for the baseline, and only the
            # deployment ECS names in reply can finish it.
            baseline = record["baseline"]
            record["rollback_deployment_id"] = self.request(baseline)
            self.save(record, "rolling_back")
            if self.healthy(self.service(), baseline, record["rollback_deployment_id"]):
                return self.save(record, "rolled_back")
            return self.result(record)

        if record["phase"] == "confirmed":
            return self.result(record)
        if record["phase"] != "submitted":
            raise ValueError("Only a submitted release may be confirmed")
        service = self.service()
        deployment_id = record.get("deployment_id")
        if not deployment_id or not self.healthy(service, record["target"], deployment_id):
            raise ValueError("The selected task revision is not running and healthy")
        good = {"commit": record["commit"], "digest": record["digest"], "task_definition": record["target"]}
        last_good = record.get("last_good")
        if record["request"]["action"] == "promote_previous":
            # The release just replaced was given up on. Bringing it back takes a new promotion.
            record.pop("previous_good", None)
        elif last_good and last_good != good:
            record["previous_good"] = last_good
        record["last_good"] = good
        return self.save(record, "confirmed")

    @staticmethod
    def primary_deployment(service, revision):
        primary = [deployment for deployment in service["deployments"] if deployment["status"] == "PRIMARY"]
        if (service["taskDefinition"] == revision and len(primary) == 1
                and primary[0]["taskDefinition"] == revision):
            return primary[0]
        return {}

    @classmethod
    def healthy(cls, service, revision, deployment_id=None):
        primary = cls.primary_deployment(service, revision)
        return (primary.get("rolloutState") == "COMPLETED" and service["runningCount"] == 1
                and (deployment_id is None or primary.get("id") == deployment_id))

    def service_in(self, record):
        service = self.service()
        if service["taskDefinition"] not in (record["baseline"], record["target"]):
            raise ValueError("Another deployment changed Family's service")
        return service

    def request(self, revision):
        """Ask ECS to run a revision, and return the ID of the deployment it answers with.

        ECS answers a request for the revision it already runs with the existing deployment, so
        asking again restarts nothing. A failed deployment starts no more tasks, so replace it.
        """
        service = {"cluster": FAMILY, "service": FAMILY, "taskDefinition": revision}
        deployment = self.primary_deployment(self.ecs.update_service(**service)["service"], revision)
        if deployment.get("rolloutState") == "FAILED":
            changed = self.ecs.update_service(**service, forceNewDeployment=True)["service"]
            deployment = self.primary_deployment(changed, revision)
        if not deployment.get("id"):
            raise RuntimeError("ECS did not acknowledge the requested revision. Request rollback with this run number.")
        return deployment["id"]

    def save(self, record, phase):
        record["phase"] = phase
        # Replace only the record this invocation read, so a write that lands late cannot undo a
        # recovery that has happened since.
        read = record.get("version")
        record["version"] = (read or 0) + 1
        self.journal.put_item(Item=record, **({
            "ConditionExpression": "#key = :read",
            "ExpressionAttributeNames": {"#key": "version"},
            "ExpressionAttributeValues": {":read": read},
        } if read else {
            "ConditionExpression": "attribute_not_exists(#key)",
            "ExpressionAttributeNames": {"#key": "service"},
        }))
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
    # With dispatch paused, a synchronous reply from this function's single slot
    # proves earlier invocations released that slot. The operator re-reads ECS and
    # the journal after the reply, since prior ECS work can still be settling.
    if isinstance(event, dict) and event.get("action") == "barrier":
        if event.keys() != {"action"}:
            raise ValueError("Unexpected fields for the Family release barrier")
        return {"phase": "drained"}

    import boto3
    from botocore.config import Config

    dynamodb = boto3.resource("dynamodb")
    # The journal reconciles ambiguous ECS writes. SDK retries would bypass it.
    ecs = boto3.client("ecs", config=Config(retries={"total_max_attempts": 1}))
    return Release(
        boto3.client("ecr"), ecs,
        dynamodb.Table(os.environ["JOURNAL"]), dynamodb.Table(os.environ["STAGE_TESTED"]),
        os.environ["REPOSITORY_NAME"], os.environ["REPOSITORY_URI"], os.environ["SERVICE_ARN"],
    ).dispatch(event)
