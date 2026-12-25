"""A made-up account for the two functions' tests: tables with their conditions, the container service, the message topic,
the rules' statement and STS."""
import copy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import approver  # noqa: E402
import handout  # noqa: E402

NOW = datetime(2027, 1, 5, 12, tzinfo=timezone.utc).timestamp()
TASK = "arn:aws:ecs:us-west-1:111122223333:task/example-restores/" + "a" * 32
OTHER = TASK[:-1] + "b"
DEFINITION = "arn:aws:ecs:us-west-1:111122223333:task-definition/example-restore-keys:3"
DIGEST = "sha256:" + "0" * 64
ROLE = "arn:aws:iam::111122223333:role/example-task"
KEY = "arn:aws:kms:us-west-1:111122223333:key/00000000-0000-0000-0000-000000000000"
PROGRAMS = {"runner": {"family": "example-restore-keys", "role": ROLE, "containers": ["restore"], "purposes": ["practice", "restore", "trial"]}}
SETTINGS = {"environment": "stage", "code_to": "message", "approvals": "approvals", "uses": "uses", "cluster": "example-cluster", "programs": PROGRAMS,
            "role": "arn:aws:iam::111122223333:role/example-restore", "key": KEY, "rules": "/example/rules",
            "log_group": "/aws/lambda/example-recovery-handout", "kept_days": "365",
            "practice_role": "arn:aws:iam::111122223333:role/example-practice",
            "place": {"account": "111122223333", "region": "us-west-1", "subnets": ["subnet-made-up"], "security_groups": ["sg-made-up"]}}


class Failed(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


class Tables:
    """DynamoDB as far as the functions use it."""

    KEYS = {"approvals": ("about", "entry"), "uses": ("id",)}

    def __init__(self):
        self.items = {name: {} for name in self.KEYS}

    def key(self, table, item):
        return tuple(item[k]["S"] for k in self.KEYS[table])

    def holds(self, there, condition, values):
        if condition in ("attribute_not_exists(id)", "attribute_not_exists(about)"):
            return there is None
        if condition == "attribute_exists(about)":
            return there is not None
        if condition == "#i = :i":
            return there is not None and there["id"] == values[":i"]
        if condition == "#r = :r":
            return there is not None and there["restore"] == values[":r"]
        assert condition == "#c = :c", condition
        return there is not None and there["count"] == values[":c"]

    def put_item(self, TableName, Item, ConditionExpression=None, ExpressionAttributeNames=None, ExpressionAttributeValues=None):
        at = self.key(TableName, Item)
        if ConditionExpression is not None and not self.holds(self.items[TableName].get(at), ConditionExpression, ExpressionAttributeValues):
            raise Failed("ConditionalCheckFailedException")
        self.items[TableName][at] = copy.deepcopy(Item)

    def get_item(self, TableName, Key, ConsistentRead):
        assert ConsistentRead
        item = self.items[TableName].get(self.key(TableName, Key))
        return {"Item": copy.deepcopy(item)} if item else {}

    def query(self, TableName, ConsistentRead, KeyConditionExpression, ExpressionAttributeValues):
        assert ConsistentRead and KeyConditionExpression == "about = :a"
        about = ExpressionAttributeValues[":a"]["S"]
        return {"Items": [copy.deepcopy(i) for k, i in sorted(self.items[TableName].items()) if k[0] == about]}

    def transact_write_items(self, TransactItems):
        writes = []
        for part in TransactItems:
            (kind, p), = part.items()
            at = self.key(p["TableName"], p["Item" if kind == "Put" else "Key"])
            if not self.holds(self.items[p["TableName"]].get(at), p["ConditionExpression"], p.get("ExpressionAttributeValues")):
                raise Failed("TransactionCanceledException")
            if kind == "Put":
                writes.append((p["TableName"], at, p["Item"]))
        for table, at, item in writes:
            self.items[table][at] = copy.deepcopy(item)


def headers(purpose, code, serial):
    """A task's signed headers as far as their form goes; no signature is checked here."""
    names = ";".join(("content-type", "host", "x-amz-date", *handout.OURS))
    return {"content-type": "application/x-www-form-urlencoded", "x-amz-date": "20270105T120000Z",
            "x-family-restore-function": "example-recovery-handout", "x-family-restore-purpose": purpose,
            handout.REQUEST_HEADER: hashlib.sha256(f"{purpose}\n{code}".encode()).hexdigest(),
            "authorization": f"AWS4-HMAC-SHA256 Credential=x, SignedHeaders={names}, Signature={serial}"}


class Account:
    """What the functions call their clients."""

    code_of = staticmethod(lambda error: getattr(error, "code", None))

    def __init__(self):
        self.dynamodb, self.ecs, self.ssm, self.sts, self.ec2, self.logs = Tables(), self, self, self, self, self
        self.groups = ["sg-made-up"]
        # what becomes of the harmless change: "refused" by an organization rule, "goes through", or "denied" for another reason
        self.change = "refused"
        self.messages, self.assumed, self.silent = [], [], False
        self.statement = self.rules("on", "2027-01-01T00:00:00Z")
        self.tasks = {arn: self.task_of(arn) for arn in (TASK, OTHER)}
        self.definition = {
            "taskDefinitionArn": DEFINITION, "family": "example-restore-keys", "revision": 3, "status": "ACTIVE",
            "networkMode": "awsvpc", "cpu": "1024", "memory": "4096", "volumes": [], "placementConstraints": [],
            "taskRoleArn": ROLE, "executionRoleArn": "arn:aws:iam::111122223333:role/family-stage-restore-execution",
            "containerDefinitions": [{
                "name": "restore", "image": "r.example/keys@" + DIGEST, "essential": True, "command": ["serve"], "cpu": 0,
                "portMappings": [], "mountPoints": [], "volumesFrom": [], "linuxParameters": {"initProcessEnabled": True, "capabilities": {"drop": ["ALL"]}},
                "ulimits": [{"name": "core", "softLimit": 0, "hardLimit": 0}],
                "environment": [{"name": "RESTORE_ENVIRONMENT", "value": "staging"}]}]}
        self.folder = Path(tempfile.mkdtemp())
        ends = {"Effect": "Deny", "Action": "*", "Resource": "*", "Condition": {"DateGreaterThanEquals": {"aws:CurrentTime": "@END@"}}}
        for name in ("trial", "restore", "way"):
            (self.folder / f"session-{name}.json").write_text(json.dumps({"Version": "2012-10-17", "Statement": [{"Sid": name, "Names": "lr@PAIR@_*"}, ends]}))

    @staticmethod
    def rules(state, since):
        return {"v": 1, "environment": "stage", "account": "111122223333", "key": KEY, "rules": state, "since": since,
                "written_at": "2027-01-05T11:00:00Z"}

    def task_of(self, arn):
        return {"taskArn": arn, "taskDefinitionArn": DEFINITION, "lastStatus": "RUNNING", "launchType": "FARGATE",
                "startedAt": datetime.fromtimestamp(NOW - 600, timezone.utc),
                "containers": [{"name": "restore", "imageDigest": DIGEST}], "overrides": {"containerOverrides": [{"name": "restore"}]},
                "attachments": [{"details": [{"name": "subnetId", "value": "subnet-made-up"},
                                             {"name": "networkInterfaceId", "value": "eni-made-up"}]}]}

    def publish(self, message):
        if self.silent:
            raise Failed("InternalError")
        self.messages.append(message)

    def put_retention_policy(self, logGroupName, retentionInDays):
        assert (logGroupName, retentionInDays) == ("/aws/lambda/example-recovery-handout", 365)
        if self.change == "goes through":
            return
        error = Failed("AccessDeniedException")
        error.response = {"Error": {"Code": "AccessDeniedException"}}
        error.args = ("an explicit deny in a service control policy" if self.change == "refused" else "not allowed",)
        raise error

    def describe_tasks(self, cluster, tasks):
        assert cluster == "example-cluster"
        return {"tasks": [copy.deepcopy(self.tasks[t]) for t in tasks if t in self.tasks]}

    def describe_network_interfaces(self, NetworkInterfaceIds):
        assert NetworkInterfaceIds == ["eni-made-up"]
        return {"NetworkInterfaces": [{"Groups": [{"GroupId": g} for g in self.groups]}]}

    def describe_task_definition(self, taskDefinition):
        return {"taskDefinition": self.definition}

    def get_parameter(self, Name):
        if self.statement is None:
            raise Failed("ParameterNotFound")
        return {"Parameter": {"Value": self.statement if isinstance(self.statement, str) else json.dumps(self.statement)}}

    def assume_role(self, **asked):
        self.assumed.append(asked)
        return {"Credentials": {"AccessKeyId": "made-up-id", "SecretAccessKey": "made-up-secret", "SessionToken": "made-up-token"}}

    # --- what a test does ---

    def owner(self, event, now=NOW):
        return approver.answer(event, SETTINGS, self, now, lambda _line: None)

    def accept(self, now=NOW - 2 * 86400, why="example reason"):
        self.owner({"op": "accept", "program": "runner", "definition": DEFINITION, "digest": DIGEST, "why": why}, now)

    def approve(self, task=TASK, now=NOW, restore="r_example", purpose="trial", environment="stage", pair=2):
        """Approves, and returns the code from the message that went."""
        self.owner({"op": "approve", "task": task, "purpose": purpose, "restore": restore, "environment": environment, "pair": pair}, now)
        return re.search(r"CODE: (\w{8})", self.messages[-1]).group(1)

    def ask(self, code, task=TASK, now=NOW, purpose="trial", settings=SETTINGS, who=None):
        """Asks for the session as `task`: the stand-in for the check that is not decided yet says who is calling."""
        self.asked = getattr(self, "asked", 0) + 1
        signed = headers(purpose, code, self.asked)
        return handout.answer({"purpose": purpose, "code": code, "caller": signed}, "arn:made-up:function", settings, self, now,
                              who or (lambda *_: task), self.folder, lambda _line: None)
