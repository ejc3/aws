"""The owner's part of opening Family's recovery key (dolphin-labs docs/family/RESTORE-RUNNER.md, "The recovery key"): accepting a
program, and approving one run of it. It gives no session and has no right to take one.

The owner calls it, signed in as themselves:
  {"op": "accept",   "program": "runner", "definition": "<task definition ARN with its revision>", "digest": "sha256:...", "commit": "<dolphin-labs' commit it was built from>", "why": "..."}
  {"op": "withdraw", ...the first three}
  {"op": "approve",  "task": "<task ARN>", "purpose": "trial", "restore": "<id>", "environment": "stage", "pair": 2}

Each sends its message first: if that isn't taken, nothing is written. An approval has a code. The message carries it and the answer to the
command doesn't, or, for a person on a device that no program reaches, the other way round (CODE_TO). On staging alone, for practices without
the owner, a machine that approves can be shown it as well: production refuses to run so.
"""

from datetime import datetime, timezone
import hashlib
import json
import os
import re
import secrets
import uuid

# The made-up ones open made-up things only, by a role of their own (handout.py). "rehearsal" is a whole restore of a made-up key service, and writes there.
MADE_UP = ("practice", "rehearsal")
PURPOSES = (*MADE_UP, "trial", "restore")
# The first thing that the owner reads on the phone. It's written here and nowhere else, so that no program that sends them a command can say otherwise.
OPENS = {"practice": "MADE-UP data, nothing real is opened.", "rehearsal": "MADE-UP data, nothing real is opened.",
         "trial": "a REAL copy of the keys to Family's data is opened.", "restore": "a REAL restore of Family, with everybody's data."}
WHY = re.compile(r"[^\r\n]{1,200}")
COMMIT = re.compile(r"[0-9a-f]{40}")
# No I, L, O, 0 or 1; the last of eight is a check of the other seven, so that a slip of the finger doesn't spend an approval.
ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
DEFINITION = re.compile(r"arn:aws:ecs:[a-z0-9-]+:\d{12}:task-definition/[A-Za-z0-9_-]+:\d+")
TASK = re.compile(r"arn:aws:ecs:[a-z0-9-]+:\d{12}:task/[A-Za-z0-9_-]+/[0-9a-f]{32}")
RESTORE = re.compile(r"[A-Za-z0-9_-]{1,40}")
LASTS = 15 * 60  # seconds in which an approval has to be used
RECENT = 24 * 3600  # an acceptance younger than this is said first in the message with the code
CLOCKS = 60  # seconds that two of AWS's clocks may be apart

# What a program's task definition has to be, field for field: the same image registered with another command or
# environment is another program. These are what modules/family-restore-tasks registers; a change there is a change here.
EXECUTION_ROLE = {"stage": "family-stage-restore-execution", "production": "family-prod-restore-execution"}
ENVIRONMENT_NAME = {"stage": "staging", "production": "production", "rehearsal": "rehearsal"}
COMMANDS = {"runner": ["serve"], "rehearsal": ["serve"]}


def environment_of(program, settings):
    """What a program restores: this function's own environment, but for the rehearsal's program, which knows no other than its own."""
    return "rehearsal" if program == "rehearsal" else settings["environment"]
# what AWS says of a definition besides what it runs; any field not named here or below is refused
OF_A_DEFINITION = frozenset((
    "taskDefinitionArn", "family", "revision", "status", "requiresAttributes", "compatibilities", "requiresCompatibilities",
    "registeredAt", "registeredBy", "networkMode", "cpu", "memory", "runtimePlatform", "enableFaultInjection",
    "containerDefinitions", "taskRoleArn", "executionRoleArn", "volumes", "placementConstraints"))
EMPTY_IN_A_CONTAINER = ("portMappings", "mountPoints", "volumesFrom", "systemControls")


class Refused(Exception):
    """Said to the caller as it is: nothing was written."""


def check_of(seven):
    return ALPHABET[sum((i + 1) * ALPHABET.index(c) for i, c in enumerate(seven)) % len(ALPHABET)]


def new_code():
    seven = "".join(secrets.choice(ALPHABET) for _ in range(7))
    return seven + check_of(seven)


def hashed(code, approval):
    """Slow on purpose, and salted with the approval's id: a read of the table doesn't give the code."""
    return hashlib.scrypt(code.encode(), salt=approval.encode(), n=2**14, r=8, p=1, dklen=32).hex()


def image_about(program, definition, digest):
    return f"image#{program}#{definition}#{digest}"


def headline(purpose, settings):
    """How a message begins. A phone shows only this, and a real restore's must never look like one of the many practice ones."""
    return f"Family recovery key ({settings['environment']})" + {"practice": ", PRACTICE with made-up copies", "rehearsal": ", REHEARSAL with made-up households"}.get(purpose, "")


def need(event, name, pattern):
    value = event.get(name)
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise Refused(f"{name} is missing or does not read")
    return value


def the_program(event, programs):
    name = event.get("program")
    if name not in programs:
        raise Refused("there is no such program")
    return name


def put_once(table, name, item):
    table.put_item(TableName=name, Item=item, ConditionExpression="attribute_not_exists(about)")


def definition_is(registered, program, settings, digest, role):
    """None, or what is not as the reviewed program's definition has to be."""
    if set(registered) - OF_A_DEFINITION:
        return "it has a field that is not known"
    if registered.get("volumes") or registered.get("placementConstraints") or registered.get("enableFaultInjection"):
        return "it has volumes, placement rules or fault injection"
    account = registered["taskDefinitionArn"].split(":")[4]
    if registered.get("executionRoleArn") != f"arn:aws:iam::{account}:role/{EXECUTION_ROLE[settings['environment']]}":
        return "it has another execution role"
    if role is not None and registered.get("taskRoleArn") != role:
        return "it has another task role"
    containers = registered.get("containerDefinitions") or []
    named = settings["programs"][program]["containers"]
    if len(containers) != 1 or [c.get("name") for c in containers] != named:
        return "it has other containers than the one"
    c = containers[0]
    expected = {
        "name": named[0], "essential": True, "command": COMMANDS.get(program), "cpu": 0,
        "linuxParameters": {"initProcessEnabled": True, "capabilities": {"drop": ["ALL"]}}, "ulimits": [{"name": "core", "softLimit": 0, "hardLimit": 0}],
        "environment": [{"name": "RESTORE_ENVIRONMENT", "value": ENVIRONMENT_NAME[environment_of(program, settings)]}]}
    if not str(c.get("image", "")).endswith("@" + digest):
        return "its image is not named by the accepted digest"
    for field, value in c.items():
        if field == "linuxParameters" and isinstance(value, dict) and (value.get("capabilities") or {}).get("add") == []:
            value = {**value, "capabilities": {k: v for k, v in value["capabilities"].items() if k != "add"}}  # AWS may say "none added" too
        if field == "image" or (field in EMPTY_IN_A_CONTAINER and value == []):
            continue
        if field not in expected or value != expected[field]:
            return f"its container's {field} is not the expected one"
    missing = [f for f in expected if f != "cpu" and f not in c]
    return f"its container has no {missing[0]}" if missing or COMMANDS.get(program) is None else None


def overridden(task, containers):
    """Whether anything was given to a task at its start. A restore needs nothing, so every field counts, whatever its value, but the two that AWS
    gives for an untouched task: each container's name with nothing else of it, and an empty list of accelerators."""
    given = dict(task.get("overrides") or {})
    listed = given.pop("containerOverrides", [])
    return given not in ({}, {"inferenceAcceleratorOverrides": []}) or not isinstance(listed, list) or any(set(one) != {"name"} or one["name"] not in containers for one in listed)


def accepted_lines(clients, settings, about):
    """The times a program was accepted, newest last, and whether it was taken back."""
    entries = sorted(i["entry"]["S"] for i in clients.dynamodb.query(
        TableName=settings["approvals"], ConsistentRead=True, KeyConditionExpression="about = :a",
        ExpressionAttributeValues={":a": {"S": about}})["Items"])
    return [e for e in entries if e.startswith("accepted#")], "withdrawn" in entries


def image(event, settings, clients, now, entry):
    """Each acceptance is a line of its own, with when and why; none is written over. Taking one back is for good."""
    program = the_program(event, settings["programs"])
    definition, digest = need(event, "definition", DEFINITION), need(event, "digest", DIGEST)
    if definition.split("/")[1].split(":")[0] != settings["programs"][program]["family"]:
        raise Refused("that definition is another program's")
    about = image_about(program, definition, digest)
    line = {"about": {"S": about}, "made": {"N": str(int(now))}}
    said = f"{program}\n{definition}\n{digest}"
    if entry == "accepted":
        why, commit = need(event, "why", WHY), need(event, "commit", COMMIT)
        registered = clients.ecs.describe_task_definition(taskDefinition=definition)["taskDefinition"]
        wrong = definition_is(registered, program, settings, digest, settings["programs"][program]["role"])
        if wrong:
            raise Refused(f"that definition is not the reviewed program's: {wrong}")
        if accepted_lines(clients, settings, about)[1]:
            raise Refused("it was withdrawn, which is for good")
        line["entry"], line["why"], line["commit"] = {"S": f"accepted#{int(now):010d}"}, {"S": why}, {"S": commit}
        word, said = "accepted", f"{said}\nsaid to be from {commit}\nwhy: {why}\nIt counts for a trial from {datetime.fromtimestamp(now + settings['trial_waits'], timezone.utc):%Y-%m-%d %H:%M} UTC."
    else:
        line["entry"], word = {"S": "withdrawn"}, "withdrawn: it is never accepted again"
    clients.publish(f"Family recovery key ({settings['environment']}): a program was {word}.\n{said}")
    try:
        put_once(clients.dynamodb, settings["approvals"], line)
    except Exception as error:
        if clients.code_of(error) == "ConditionalCheckFailedException":
            raise Refused("that line is there already") from None
        raise
    return {"done": entry}


def approve(event, settings, clients, now):
    task = need(event, "task", TASK)
    restore = need(event, "restore", RESTORE)
    purpose, environment, pair = event.get("purpose"), event.get("environment"), event.get("pair")
    if purpose not in PURPOSES:
        raise Refused("the purpose is practice, rehearsal, trial or restore")
    if type(pair) is not int or not 2 <= pair <= 999999:
        raise Refused("pair is the new pair's number")
    found = clients.ecs.describe_tasks(cluster=settings["cluster"], tasks=[task]).get("tasks", [])
    if len(found) != 1 or found[0].get("taskArn") != task or found[0].get("lastStatus") != "RUNNING":
        raise Refused("that task is not running in the restores' cluster")
    definition = found[0]["taskDefinitionArn"]
    family = definition.split("/")[1].split(":")[0]
    names = [n for n, p in settings["programs"].items() if p["family"] == family]
    if not names:
        raise Refused("that task runs no restore program")
    program = names[0]
    if environment != environment_of(program, settings):
        raise Refused(f"this is {environment_of(program, settings)}")
    if purpose not in settings["programs"][program]["purposes"]:
        raise Refused("that program is not approved for this purpose")
    if overridden(found[0], settings["programs"][program]["containers"]):
        raise Refused("something of the task was overridden at its start: start it anew, with nothing given")
    digests = {c.get("imageDigest") for c in found[0].get("containers", [])}
    if len(digests) != 1 or not DIGEST.fullmatch(str(next(iter(digests)))):
        raise Refused("the task's image can't be told")
    digest = digests.pop()
    about = image_about(program, definition, digest)
    times, withdrawn = accepted_lines(clients, settings, about)
    if not times or withdrawn:
        raise Refused("this program is not accepted, or was withdrawn")
    seconds = max(0, int(now) - int(times[-1].split("#")[1]))
    age = f"{seconds // 60} minutes" if seconds < 7200 else f"{seconds // 3600} hours"
    line = clients.dynamodb.get_item(TableName=settings["approvals"], Key={"about": {"S": about}, "entry": {"S": times[-1]}}, ConsistentRead=True)["Item"]
    approval, code = uuid.uuid4().hex, new_code()
    # one record for each task and purpose, which this function alone writes over: an earlier code is dead the moment a later one
    # is written, and there is one place where that is so
    key = {"about": {"S": f"task#{task}"}, "entry": {"S": f"approval#{purpose}"}}
    before = clients.dynamodb.get_item(TableName=settings["approvals"], Key=key, ConsistentRead=True).get("Item")
    number = int(before["number"]["N"]) + 1 if before else 1
    replaces = f" It replaces approval {number - 1}: that code no longer counts." if before else ""
    clients.publish(
        f"{headline(purpose, settings)}: {OPENS[purpose]}\n"
        + (f"This program was accepted only {age} ago. If you didn't expect that, don't pass on the code.\n"
           if seconds < RECENT and purpose not in MADE_UP else "") +
        "If nobody has asked you to do this just now, give the code to nobody, and tell us.\n"
        "Approve this only if every line matches the screen.\n"
        f"This is approval {number} for this step.{replaces}\n"
        f"The program was last accepted {age} ago. It is said to be from {line['commit']['S']}, checksum {digest[7:23]}.\n"
        f"environment: {environment}\nrestore: {restore}\nnew pair: {pair}\npurpose: {purpose}\ntask: {task}\n"
        + {"message": f"CODE: {code}\n", "person": "The code is shown in the window in which this was approved.\n",
           "machine": "The code went to the machine that approved this, on staging alone. Nobody needs anything from you.\n"}[settings["code_to"]] +
        f"Use it before {datetime.fromtimestamp(now + LASTS, timezone.utc):%H:%M} UTC.")
    clients.dynamodb.put_item(TableName=settings["approvals"], Item={
        **key, "id": {"S": approval}, "number": {"N": str(number)}, "made": {"N": str(int(now))}, "purpose": {"S": purpose},
        "program": {"S": program}, "definition": {"S": definition}, "digest": {"S": digest}, "restore": {"S": restore},
        "environment": {"S": environment}, "pair": {"N": str(pair)}, "code": {"S": hashed(code, approval)}})
    # Only now, with the message on its way and the approval written down. It ties the approval to the restore's own window, where it's typed.
    return {"sent": True, **({"code": code} if settings["code_to"] in ("person", "machine") else {})}


def answer(event, settings, clients, now, log=print):
    op = event.get("op") if isinstance(event, dict) else None
    try:
        if op == "accept":
            result = image(event, settings, clients, now, "accepted")
        elif op == "withdraw":
            result = image(event, settings, clients, now, "withdrawn")
        elif op == "approve":
            result = approve(event, settings, clients, now)
        else:
            raise Refused("op is accept, withdraw or approve")
    except Refused as no:
        log(json.dumps({"refused": str(no)}))
        # a refused try is told as well; if that fails, the call fails with that, which is counted and alarmed
        clients.publish(f"Family recovery key ({settings['environment']}): a request to approve or accept was refused: {no}")
        raise
    log(json.dumps({"done": op}))
    return result


def settings_of(env):
    # From this function's own settings, and before anything else: whoever sets it so gets no answer at all there.
    if env.get("CODE_TO") == "machine" and env["ENVIRONMENT"] != "stage":
        raise RuntimeError("outside staging a machine is never shown a code")
    return {"environment": env["ENVIRONMENT"], "approvals": env["APPROVALS"], "cluster": env["CLUSTER"],
            "programs": json.loads(env["PROGRAMS"]), "code_to": env.get("CODE_TO"),
            "trial_waits": int(env["TRIAL_WAITS"])}


class Clients:
    def __init__(self, env):
        import boto3

        self.dynamodb, self.ecs, self.sns = boto3.client("dynamodb"), boto3.client("ecs"), boto3.client("sns")
        self.topic = env["TOPIC"]

    def publish(self, message):
        self.sns.publish(TopicArn=self.topic, Message=message)

    @staticmethod
    def code_of(error):
        return getattr(error, "response", {}).get("Error", {}).get("Code")


def handler(event, context):
    import time

    return answer(event, settings_of(os.environ), Clients(os.environ), time.time())
