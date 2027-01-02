"""Release Family staging's API as an exact image, once its task definition names one by digest (dolphin-labs #8269).

Nobody hands this function a task definition of their own. A release copies the last definition that came up and changes
only the API's image, to one that main's workflow published. "settings" starts the definition Terraform registered last,
and only with the image that is already running. "back" returns to the definition that ran before.

The journal keeps what was started, in order, and which of it came up. ECS alone can't say that later: it may have gone
back by itself in between.
"""
import re
import time

FAMILY = "family"
SERVICE = {"cluster": "family", "service": "family"}
REPO = "family/api"
BROKER = "family-stage-api-release"
KEY = {"stage": "family"}
PROPAGATION_SECONDS = 300
HISTORY = 40
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
# What Register takes from Describe's answer; the rest (status, revision, ...) is ECS's own.
TASK_FIELDS = {
    "family", "taskRoleArn", "executionRoleArn", "networkMode", "containerDefinitions", "volumes",
    "placementConstraints", "requiresCompatibilities", "cpu", "memory", "pidMode", "ipcMode", "proxyConfiguration",
    "inferenceAccelerators", "ephemeralStorage", "runtimePlatform", "enableFaultInjection",
}


def proof_key(older, newer):
    """The journal's key for "commit `older` was run on the database that commit `newer` left, and passed" (#8269)."""
    return {"stage": f"runs-on#{older}#{newer}"}


class Pinned:
    def __init__(self, ecr, ecs, ssm, table, repo_uri, settings_parameter, *, now=time.time, sleep=time.sleep):
        self.ecr, self.ecs, self.ssm, self.table = ecr, ecs, ssm, table
        self.repo_uri, self.settings_parameter = repo_uri, settings_parameter
        self.now, self.sleep = now, sleep

    # ---------------------------------------------------------------- what is there

    def service(self):
        """The service and its one current deployment."""
        answer = self.ecs.describe_services(cluster=SERVICE["cluster"], services=[SERVICE["service"]])
        if answer.get("failures") or len(answer["services"]) != 1:
            raise ValueError("Could not find the Family staging service")
        service = answer["services"][0]
        if service["status"] != "ACTIVE" or service["desiredCount"] != 1:
            raise ValueError("Family staging must be active with one desired task")
        return self.primary(service)

    @staticmethod
    def primary(service):
        found = [d for d in service["deployments"] if d["status"] == "PRIMARY"]
        if len(found) != 1:
            raise ValueError("Expected one primary Family staging deployment")
        return found[0]

    def definition(self, arn, include=("TAGS",)):
        """A definition, its API image and its tags."""
        answer = self.ecs.describe_task_definition(taskDefinition=arn, include=list(include))
        found = answer["taskDefinition"]
        if found["family"] != FAMILY or found["taskDefinitionArn"] != arn:
            raise ValueError("Expected a task definition of Family staging")
        images = [c["image"] for c in found["containerDefinitions"] if c["name"] == "api"]
        if len(images) != 1:
            raise ValueError("Expected exactly one Family API container")
        return found, images[0], {t["key"]: t["value"] for t in answer.get("tags", [])}

    def digest(self, image):
        """The digest an image is pinned to in Family's own repository, or None."""
        name, _, digest = image.partition("@")
        return digest if name == self.repo_uri and DIGEST.fullmatch(digest) else None

    def is_pinned(self):
        # Without the tags: a release by tag must not come to depend on being allowed to read them.
        return self.digest(self.definition(self.service()["taskDefinition"], include=())[1]) is not None

    def startable(self, arn):
        found, image, _ = self.definition(arn)
        if found["status"] != "ACTIVE":
            raise ValueError(f"{arn} was deregistered, and ECS doesn't start it")
        digest = self.digest(image)
        if not digest:
            raise ValueError(f"{arn} doesn't name the API's image by digest")
        answer = self.ecr.batch_get_image(repositoryName=REPO, imageIds=[{"imageDigest": digest}])
        if answer.get("failures") or {i["imageId"]["imageDigest"] for i in answer["images"]} != {digest}:
            raise ValueError(f"The image of {arn} isn't in the repository any more")
        return found, digest

    def read(self):
        return self.table.get_item(Key=KEY, ConsistentRead=True).get("Item", {})

    def observe(self, record, current):
        """The journal with what ECS says now: the last start came up, or something else is up instead of it."""
        history = [dict(e) for e in record.get("history", [])]
        # ECS hasn't moved since the last request: that one is still on its way, or got lost.
        unmoved = current["id"] == record.get("change", {}).get("baseline")
        if current.get("rolloutState") == "COMPLETED" and not unmoved:
            arn = current["taskDefinition"]
            if not history or history[-1]["task_definition"] != arn:
                # ECS went back by itself, or somebody moved the service by hand.
                _, image, tags = self.definition(arn)
                digest = self.digest(image)
                known = [e for e in history if e["task_definition"] == arn]
                if digest:
                    # What an operator left stays left, also when ECS returned to it because the way back failed.
                    history.append({"task_definition": arn, "digest": digest,
                                    "commit": known[-1]["commit"] if known else tags.get("FamilyCommit"),
                                    **({"left": True} if known and known[-1].get("left") else {})})
            if history and history[-1]["task_definition"] == arn:
                history[-1]["up"] = True
        return {**record, **KEY, "history": history[-HISTORY:]}

    # ---------------------------------------------------------------- starting something

    def settle(self, change):
        """The deployment an earlier request without an answer made; None if it made none and may be sent again."""
        for delay in (0, 1, 2, 4):
            if delay:
                self.sleep(delay)
            current = self.service()
            if current["taskDefinition"] == change["target"] and current["id"] != change["baseline"]:
                return current
            if current["id"] != change["baseline"]:
                return None  # something newer took its place
        if self.now() - int(change["attempted_at"]) < PROPAGATION_SECONDS:  # the journal gives numbers back as Decimal
            raise RuntimeError("The ECS submission is uncertain; retry after its five-minute propagation window")
        return None

    def start(self, record, request, arn, commit, digest, current):
        """Point the service at a definition. The journal knows before ECS is asked."""
        change = {"request": request, "target": arn, "baseline": current["id"], "attempted_at": int(self.now())}
        last = record["history"][-1] if record["history"] else {}
        if last.get("task_definition") != arn or last.get("up"):
            record["history"] = [*record["history"], {"task_definition": arn, "commit": commit, "digest": digest}][-HISTORY:]
        record["change"] = change
        self.table.put_item(Item=record)
        started = self.primary(self.ecs.update_service(**SERVICE, taskDefinition=arn)["service"])
        if started["taskDefinition"] != arn or started["id"] == current["id"]:
            raise RuntimeError("ECS did not yet report the new deployment; retry")
        return self.acknowledge(record, started["id"])

    def acknowledge(self, record, deployment_id):
        record["change"] = {**record["change"], "deployment_id": deployment_id}
        self.table.put_item(Item=record)
        return deployment_id

    def not_while_another_rolls(self, record, current):
        """A release waits for settings and for going back: it copies what came up, and would drop the one or undo the other."""
        change = record.get("change", {})
        if "action" not in change.get("request", {}):
            return
        if "deployment_id" not in change:
            found = self.settle(change)
            if not found:
                return
            self.acknowledge(record, found["id"])
            current, change = found, record["change"]
        if current["id"] == change["deployment_id"] and current.get("rolloutState") == "IN_PROGRESS":
            raise RuntimeError(f"A \"{change['request']['action']}\" is still rolling out on Family staging; retry when it is done")

    # ---------------------------------------------------------------- the three actions

    def release(self, event):
        """The last definition that came up, with this image."""
        commit, digest, run = event["commit"], event["digest"], event["run_number"]
        prior = self.read()
        if run < prior.get("run_number", 0):
            raise ValueError("A newer workflow run has already claimed this staging service")
        same_run = run == prior.get("run_number")
        if same_run and (commit, digest) != (prior.get("commit"), prior.get("digest")):
            raise ValueError("The same workflow run cannot change its image")
        answer = self.ecr.batch_get_image(repositoryName=REPO, imageIds=[{"imageTag": commit}])
        if answer.get("failures") or len(answer["images"]) != 1:
            raise ValueError(f"Expected exactly one Family API image tagged {commit}")
        if answer["images"][0]["imageId"]["imageDigest"] != digest:
            raise ValueError("The requested digest does not match the immutable commit tag")

        current = self.service()
        failed = current.get("rolloutState") == "FAILED"
        if same_run and "deployment_id" in prior and not (failed and current["id"] == prior["deployment_id"]):
            # Its answer again, whatever runs by now: a retry must not undo a "back".
            return {**event, "deployment_id": prior["deployment_id"]}

        record = self.observe(prior, current)
        record.pop("deployment_id", None)
        record.update(event)
        change = record.get("change", {})
        unanswered = "deployment_id" not in change and change.get("request", {}).get("digest") == digest
        found = self.settle(change) if unanswered else None
        if found:
            deployment = self.acknowledge(record, found["id"])
        elif unanswered:
            deployment = self.start(record, event, change["target"], commit, digest, self.service())
        elif self.digest(self.definition(current["taskDefinition"])[1]) == digest and not failed:
            deployment = current["id"]  # this image is live or on its way already
        else:
            self.not_while_another_rolls(record, current)
            deployment = self.start(record, event, self.register(record, commit, digest), commit, digest, current)
        self.table.put_item(Item={**record, "deployment_id": deployment})
        return {**event, "deployment_id": deployment}

    def register(self, record, commit, digest):
        up = [e for e in record["history"] if e.get("up")]
        if not up:
            raise ValueError("No definition has come up yet that this release could copy. Look at the service first: "
                             "Terraform's own definition has to run once (\"settings\")")
        arn = up[-1]["task_definition"]
        self.startable(arn)
        base, _, tags = self.definition(arn)
        config = {k: v for k, v in base.items() if k in TASK_FIELDS}
        config["containerDefinitions"] = [
            {**c, "image": f"{self.repo_uri}@{digest}"} if c["name"] == "api" else c for c in config["containerDefinitions"]]
        return self.ecs.register_task_definition(**config, tags=[
            {"key": "ReleaseBroker", "value": BROKER},
            {"key": "FamilyCommit", "value": commit},
            {"key": "SettingsFrom", "value": tags.get("SettingsFrom", arn)},
        ])["taskDefinition"]["taskDefinitionArn"]

    def apply_settings(self, event):
        """Terraform's newest definition, which must hold the image that is running."""
        arn = event["task_definition"]
        registered, _ = self.registered()
        if arn != registered:
            raise ValueError(f"Terraform's newest definition is {registered}, not {arn}")
        prior, current = self.read(), self.service()
        record = self.observe(prior, current)
        done = self.repeated(record, event, current)
        if done:
            return done
        current = self.service()
        if current["taskDefinition"] == arn and current.get("rolloutState") == "COMPLETED":
            return {**event, "deployment_id": current["id"]}
        if current.get("rolloutState") == "IN_PROGRESS":
            raise RuntimeError("Something is still rolling out on Family staging; retry when it is done")
        running, commit = self.running(record, current)
        _, digest = self.startable(arn)
        if digest != running:
            raise ValueError(f"{arn} would change the API's image: staging runs {running}, and it names {digest}. "
                             "Give Terraform the running digest and apply again")
        return {**event, "deployment_id": self.start(record, event, arn, commit, digest, current)}

    def running(self, record, current):
        """The digest and commit that run now. A moving tag doesn't say it: after a failed release it names that one."""
        digest = self.digest(self.definition(current["taskDefinition"])[1])
        if digest:
            known = [e["commit"] for e in record["history"] if e["task_definition"] == current["taskDefinition"]]
            return digest, known[-1] if known else None
        arns = self.ecs.list_tasks(cluster=SERVICE["cluster"], serviceName=SERVICE["service"], desiredStatus="RUNNING")["taskArns"]
        tasks = self.ecs.describe_tasks(cluster=SERVICE["cluster"], tasks=arns)["tasks"] if arns else []
        digests = [c.get("imageDigest") for t in tasks if t["taskDefinitionArn"] == current["taskDefinition"]
                   and t["lastStatus"] == "RUNNING" for c in t["containers"] if c["name"] == "api"]
        if len(digests) != 1 or not digests[0]:
            raise RuntimeError("Expected one running Family staging task; retry")
        if digests[0] != record.get("digest"):
            raise ValueError("The image that runs isn't the last release's, so that one didn't come up. Release again first")
        return digests[0], record["commit"]

    def back(self, event):
        """The definition that ran before the one named, if its version is known to work on today's database."""
        record, current = self.read(), self.service()
        record = self.observe(record, current)
        done = self.repeated(record, event, current)
        if done:
            return done
        if "change" in record and "deployment_id" not in record["change"]:
            found = self.settle(record["change"])  # an earlier request whose answer was lost may be what runs now
            if found:
                self.acknowledge(record, found["id"])
        current = self.service()
        if current["taskDefinition"] != event["from"]:
            raise ValueError(f"Family staging runs {current['taskDefinition']}, not {event['from']}")
        if current["taskDefinition"] not in {e["task_definition"] for e in record["history"]}:
            raise RuntimeError("What runs wasn't started here and hasn't come up yet, so what it does to the database isn't "
                               "known; look again when it is done")
        target = self.way_back(record, current)
        for entry in record["history"]:
            if entry["task_definition"] == event["from"]:
                entry["left"] = True
        return {**event, "deployment_id": self.start(record, event, target["task_definition"], target["commit"], target["digest"], current)}

    def way_back(self, record, current):
        history, seen = record["history"], {current["taskDefinition"]}
        for at in range(len(history) - 1, -1, -1):
            entry = history[at]
            if entry["task_definition"] in seen:
                continue
            seen.add(entry["task_definition"])  # its latest start decides: one that failed or was left is no way back
            if not entry.get("up") or entry.get("left"):
                continue
            # The database is as everything started since this version first ran has left it, also a release that never
            # came up: a start applies its schema first. That this version came up again after one says too little: it
            # can start and still refuse what people send.
            first = next(i for i, e in enumerate(history) if e["commit"] == entry["commit"])
            for newer in dict.fromkeys(e["commit"] for e in history[first:]):
                if not entry["commit"] or not newer:
                    raise ValueError("It isn't known which versions ran on this database, so nothing says that an older one works on it")
                if newer != entry["commit"] and not self.proved(entry["commit"], newer):
                    raise ValueError(f"Nothing proves that {entry['commit']} works on the database {newer} left. "
                                     "Release a version that repairs it instead")
            self.startable(entry["task_definition"])
            return entry
        raise ValueError("There is no earlier definition to go back to")

    def proved(self, older, newer):
        found = self.table.get_item(Key=proof_key(older, newer), ConsistentRead=True).get("Item", {})
        return found.get("passed") is True

    def repeated(self, record, event, current):
        """The answer to a request that was made before, sent again if it never arrived."""
        change = record.get("change", {})
        if change.get("request") != event:
            return None
        if "deployment_id" in change:
            if current["id"] == change["deployment_id"] and current.get("rolloutState") != "FAILED":
                return {**event, "deployment_id": change["deployment_id"]}
            return None
        found = self.settle(change)
        if found:
            return {**event, "deployment_id": self.acknowledge(record, found["id"])}
        # Not on its way: asked anew, with every check, as something else may run by now.
        last = record["history"][-1]
        if self.service()["id"] == change["baseline"] and last["task_definition"] == change["target"] and not last.get("up"):
            record["history"] = record["history"][:-1]  # ECS never got it, so this start never was
        del record["change"]
        return None

    # ---------------------------------------------------------------- what is said about it

    def registered(self):
        """The definition Terraform registered last and since when, from the parameter it writes with it."""
        try:
            found = self.ssm.get_parameter(Name=self.settings_parameter)["Parameter"]
        except self.ssm.exceptions.ParameterNotFound:
            return None, None
        return found["Value"], found["LastModifiedDate"].isoformat(timespec="seconds")

    def settings(self):
        """Whether Terraform's newest settings are the ones that run. An answer it can't give counts as "waiting"."""
        registered, since = self.registered()
        current = self.service()
        arn = current["taskDefinition"]
        _, image, tags = self.definition(arn)
        if not registered:
            # Before staging is pinned Terraform starts its definitions itself, and says none here.
            return {"waiting": self.digest(image) is not None, "registered": None, "running": arn}
        running = tags.get("SettingsFrom", arn)
        waiting = running != registered or current.get("rolloutState") == "FAILED"
        return {"waiting": waiting, "registered": registered, "running": running, **({"since": since} if waiting else {})}

    def status(self):
        current = self.service()
        record = self.observe(self.read(), current)
        last = record["history"][-1] if record["history"] else {}
        said = {"task_definition": current["taskDefinition"], "rollout": current.get("rolloutState"),
                "commit": last.get("commit") if last.get("task_definition") == current["taskDefinition"] else None,
                "settings": self.settings()}
        try:
            entry = self.way_back(record, current)
            return {**said, "back": {"task_definition": entry["task_definition"], "commit": entry["commit"]}}
        except ValueError as refused:
            return {**said, "back": {"refused": str(refused)}}
