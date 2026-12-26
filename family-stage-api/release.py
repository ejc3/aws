"""Promote one immutable commit image and roll only the Family staging service.

Two ways, decided by what the service runs: `release` below moves the tag family-stage, for a task definition that names
the image by that tag; pinned.py starts an exact image, for one that names it by digest. Once staging is pinned, the first
way goes away (dolphin-labs #8269).
"""
import json
import os
import re
import time

import pinned

REPO = "family/api"
STAGE_TAG = "family-stage"
ECS_PROPAGATION_SECONDS = 300
SERVICE = {"cluster": "family", "service": "family"}


def primary(service):
    deployments = [d for d in service["deployments"] if d["status"] == "PRIMARY"]
    if len(deployments) != 1:
        raise ValueError("Expected one primary Family staging deployment")
    return deployments[0]


def check_event(event):
    if not isinstance(event, dict) or event.keys() != {"commit", "digest", "run_number"}:
        raise ValueError("Expected only commit, digest and run_number")
    commit, digest, run_number = event["commit"], event["digest"], event["run_number"]
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("Expected a full Git commit SHA")
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError("Expected a SHA-256 image digest")
    if type(run_number) is not int or not 0 < run_number < 2**63:
        raise ValueError("Expected a positive GitHub workflow run number")


def release(event, ecr, ecs, receipts, repo_uri, *, now=time.time, sleep=time.sleep):
    check_event(event)
    commit, digest, run_number = event["commit"], event["digest"], event["run_number"]
    key = {"stage": "family"}
    prior = receipts.get_item(Key=key, ConsistentRead=True).get("Item", {})
    if run_number < prior.get("run_number", 0):
        raise ValueError("A newer workflow run has already claimed this staging service")
    same_run = run_number == prior.get("run_number")
    if same_run and (commit != prior["commit"] or digest != prior["digest"]):
        raise ValueError("The same workflow run cannot change its image")

    def image(tag):
        result = ecr.batch_get_image(repositoryName=REPO, imageIds=[{"imageTag": tag}])
        if result.get("failures") or len(result["images"]) != 1:
            raise ValueError(f"Expected exactly one Family API image tagged {tag}")
        return result["images"][0]

    source = image(commit)
    if source["imageId"]["imageDigest"] != digest:
        raise ValueError("The requested digest does not match the immutable commit tag")
    previous_digest = image(STAGE_TAG)["imageId"]["imageDigest"]

    def service_state():
        result = ecs.describe_services(cluster=SERVICE["cluster"], services=[SERVICE["service"]])
        if result.get("failures") or len(result["services"]) != 1:
            raise ValueError("Could not find the Family staging service")
        service = result["services"][0]
        if service["status"] != "ACTIVE" or service["desiredCount"] != 1:
            raise ValueError("Family staging must be active with one desired task")
        return service

    service = service_state()
    definition = ecs.describe_task_definition(taskDefinition=service["taskDefinition"])["taskDefinition"]
    api_images = [c["image"] for c in definition["containerDefinitions"] if c["name"] == "api"]
    if definition["family"] != "family" or api_images != [f"{repo_uri}:{STAGE_TAG}"]:
        raise ValueError("Apply the Family staging task's rolling tag before enabling releases")

    current = primary(service)
    record = {**key, **event}
    if same_run and "deployment_id" in prior:
        if previous_digest != digest:
            raise ValueError("The staging tag moved after this release; run the latest main workflow")
        # UpdateService can succeed before DescribeServices begins returning its new
        # PRIMARY. A later administrative rollout can also supersede it. In both cases
        # replay the recorded submission and let the caller verify the actual origin.
        if current["id"] != prior["deployment_id"] or current.get("rolloutState") != "FAILED":
            return {**event, "deployment_id": prior["deployment_id"]}
    if (prior.get("digest") == digest and previous_digest == digest
            and prior.get("deployment_id") == current["id"] and current.get("rolloutState") != "FAILED"):
        # A retry, or another run for the same live image, needs no new deployment.
        record["deployment_id"] = current["id"]
    else:
        resuming = "baseline" in prior and prior["digest"] == digest and (same_run or previous_digest == digest)
        if not same_run:
            # A newer run for the same image adopts an ambiguous earlier submission.
            # Fence the earlier run while keeping its persisted observation window.
            pending = {k: prior[k] for k in ("baseline", "attempted_at")} if resuming else {}
            receipts.put_item(Item={**record, **pending})
        if previous_digest != digest:
            if resuming:
                raise ValueError("The staging tag moved during the release; run the latest main workflow")
            ecr.put_image(repositoryName=REPO, imageTag=STAGE_TAG, imageDigest=digest,
                          imageManifest=source["imageManifest"], imageManifestMediaType=source["imageManifestMediaType"])

        # UpdateService has no idempotency token and DescribeServices is eventually
        # consistent. Reconcile an unacknowledged submission before considering a
        # second force deployment, including after a Lambda timeout or restart.
        baseline = prior["baseline"] if resuming else current["id"]
        if resuming and current["id"] == baseline:
            for delay in (1, 2, 4):
                sleep(delay)
                observed = service_state()
                if observed["taskDefinition"] != service["taskDefinition"]:
                    raise RuntimeError("The staging task definition changed during reconciliation; retry")
                current = primary(observed)
                if current["id"] != baseline:
                    break
            if current["id"] == baseline and now() - int(prior["attempted_at"]) < ECS_PROPAGATION_SECONDS:
                raise RuntimeError("The ECS submission is uncertain; retry after its five-minute propagation window")
        if current["id"] == baseline or current.get("rolloutState") == "FAILED":
            baseline = current["id"]
            receipts.put_item(Item={**record, "baseline": baseline, "attempted_at": int(now())})
            started = ecs.update_service(**SERVICE, forceNewDeployment=True)["service"]
            current = primary(started)
            if current["id"] == baseline:
                raise RuntimeError("ECS did not yet report a new primary deployment; retry the workflow")
        record["deployment_id"] = current["id"]

    receipts.put_item(Item=record)
    return {**event, "deployment_id": record["deployment_id"]}


# What each way in may ask for. main's workflow and the hourly look call the function itself; a person calls its alias
# "operator". So nobody but main's workflow can choose an image, and a person can only start settings that Terraform
# registered, or go back one step.
OPERATOR = {"status": {"action"}, "settings": {"action", "task_definition"}, "back": {"action", "from"}}


def dispatch(event, qualifier, stage, by_tag):
    """`stage` is pinned.Pinned; `by_tag` releases by the moving tag."""
    action = event.get("action") if isinstance(event, dict) else None
    if qualifier == "operator":
        if not isinstance(action, str) or event.keys() != OPERATOR.get(action):
            raise ValueError("An operator may ask for status, settings (with a task_definition) or back (with from)")
        arn = event.get("task_definition", event.get("from"))
        if action != "status" and (not isinstance(arn, str) or not re.fullmatch(r"arn:aws:ecs:[a-z0-9-]+:[0-9]{12}:task-definition/family:[1-9][0-9]*", arn)):
            raise ValueError("Expected the full ARN of one of Family staging's task definitions")
        return {"status": lambda e: stage.status(), "settings": stage.apply_settings, "back": stage.back}[action](event)
    if qualifier:
        raise ValueError("Unknown way in")
    if event == {"action": "look"}:
        return stage.settings()
    check_event(event)
    answer = stage.release(event) if stage.is_pinned() else by_tag(event)
    # The release has happened by now. Whatever goes wrong with this question must not turn it red, but it is said.
    try:
        settings = stage.settings()
    except Exception as error:
        settings = {"waiting": None, "error": type(error).__name__}
    return {**answer, "settings": settings}


def metric(settings, now):
    """One line of log that CloudWatch reads as the metric SettingsWaiting (family-stage-api.tf has its alarm)."""
    return json.dumps({
        "_aws": {"Timestamp": int(now * 1000), "CloudWatchMetrics": [{
            "Namespace": "FamilyStageRelease", "Dimensions": [[]], "Metrics": [{"Name": "SettingsWaiting"}]}]},
        "SettingsWaiting": int(settings["waiting"]), "settings": settings,
    })


def handler(event, context):
    import boto3
    from botocore.config import Config

    # UpdateService has no client token. The journal handles retries across invocations.
    ecs = boto3.client("ecs", config=Config(retries={"total_max_attempts": 1}))
    ecr = boto3.client("ecr")
    table = boto3.resource("dynamodb").Table(os.environ["RECEIPT_TABLE"])
    repo_uri = os.environ["REPOSITORY_URI"]
    stage = pinned.Pinned(ecr, ecs, boto3.client("ssm"), table, repo_uri, os.environ["SETTINGS_PARAMETER"])
    # arn:aws:lambda:<region>:<account>:function:<name>[:<alias>]
    qualifier = ":".join(context.invoked_function_arn.split(":")[7:])
    answer = dispatch(event, qualifier, stage, lambda e: release(e, ecr, ecs, table, repo_uri))
    if event == {"action": "look"}:
        print(metric(answer, time.time()))
    return answer
