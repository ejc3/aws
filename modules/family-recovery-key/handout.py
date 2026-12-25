"""Hands a session of the recovery key's restore role to the one task a person approved, once (dolphin-labs
docs/family/RESTORE-RUNNER.md, "The recovery key"). It can't make an approval: it has no right to write one.

For "trial" and "restore" it goes on only while the organization's rules are on: the statement says so, and it has itself just
been refused one harmless change. "practice" and "rehearsal" take another role, which can open nothing real.

A restore's task calls it: {"purpose": "trial", "code": "ABCDEFGH", "caller": {...}}
It answers {"status": "ok", "session": {...}}, for a whole restore with "try": true or false beside it (a try's session opens no copy), or one of none, spent, ended, number, wrong, refused.

A whole restore ("restore") can read and write only the locks of the one new pair that was approved: its number goes into the session. Each number is given to one restore, and for a day.
"""

from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re

import approver
import caller
import check

SESSION = 3600
LASTS = approver.LASTS
# a task older than this gets no first session
OLDEST = 4 * 3600
POLICY_MAX = 2048
END, PAIR = "@END@", "@PAIR@"
# how long a new pair's number is good for, from its first session: what the restore made has to be opened within a day, and from then on its locks are in use
NUMBER_LASTS = 24 * 3600
# among the headers the task signs: the SHA-256 of what it asks for, so that nobody can put another code to its question
REQUEST_HEADER = "x-family-restore-request"
# the signature's headers and ours: nothing else is taken, and ours are under the signature
OURS = ("x-family-restore-function", "x-family-restore-purpose", REQUEST_HEADER)
TAKEN = frozenset(("authorization", "content-type", "x-amz-date", "x-amz-security-token", *OURS))


def signed_request(headers):
    """The task's headers, checked for their form before anything is made of them; who they name is caller.py's to say."""
    if not isinstance(headers, dict) or not set(headers) <= TAKEN or not all(isinstance(v, str) for v in headers.values()):
        return False
    under = re.search(r"SignedHeaders=([a-z0-9;-]+),", headers.get("authorization", ""))
    return bool(under) and all(name in headers and name in under.group(1).split(";") for name in OURS)


class Refused(Exception):
    """Told to the owner and logged; the caller hears only "refused"."""


class Answer(Exception):
    """A status that is not a refusal, with the approval it is about."""

    def __init__(self, status, approval=None):
        super().__init__(status)
        self.status, self.approval = status, approval


def iso(at):
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def rules(clients, settings, now):
    """Since when the organization's rules are on, or None while they are off. Anything unclear refuses."""
    try:
        said = json.loads(clients.ssm.get_parameter(Name=settings["rules"])["Parameter"]["Value"])
        ours = (said["v"], said["environment"], said["key"], said["account"]) == (
            1, settings["environment"], settings["key"], settings["place"]["account"])
        written = datetime.fromisoformat(said["written_at"].replace("Z", "+00:00")).timestamp()
        if ours and written <= now + 60:
            if said["rules"] == "off" and said["since"] is None:
                return None
            if said["rules"] == "on":
                since = datetime.fromisoformat(said["since"].replace("Z", "+00:00")).timestamp()
                if since <= now:
                    return since
    except Exception:
        pass
    raise Refused("the statement about the rules is missing or does not read")


def used(clients, settings, key):
    return clients.dynamodb.get_item(TableName=settings["uses"], Key={"id": {"S": key}}, ConsistentRead=True).get("Item")


def described(clients, settings, arn):
    found = clients.ecs.describe_tasks(cluster=settings["cluster"], tasks=[arn]).get("tasks", [])
    if len(found) != 1 or found[0].get("taskArn") != arn:
        raise Refused("that task is not in the restores' cluster")
    return found[0]


def program_of(settings, definition, purpose):
    family = definition.split("/")[1].split(":")[0]
    for name, program in settings["programs"].items():
        if program["family"] == family:
            if purpose not in program["purposes"]:
                raise Refused("that program gets no session for this purpose")
            return name, program
    raise Refused("that task runs no restore program")


def looked_at(clients, settings, task, approval, name, program):
    """Everything about the running task that has to be as approved. Who started it is not looked at: that is free text."""
    definition = task["taskDefinitionArn"]
    if definition != approval["definition"]["S"]:
        raise Refused("the task runs another revision than the one approved")
    if task.get("lastStatus") != "RUNNING" or task.get("launchType") != "FARGATE":
        raise Refused("the task is not running on Fargate")
    containers = task.get("containers", [])
    if sorted(c.get("name") for c in containers) != sorted(program["containers"]):
        raise Refused("the task's containers are not the expected ones")
    if any(c.get("imageDigest") != approval["digest"]["S"] for c in containers):
        raise Refused("the task runs another image than the one approved")
    if approver.overridden(task, program["containers"]):
        raise Refused("something of the task was overridden at its start")
    subnets = [d["value"] for a in task.get("attachments", []) for d in a.get("details", []) if d.get("name") == "subnetId"]
    if not subnets or any(s not in settings["place"]["subnets"] for s in subnets):
        raise Refused("the task is in another network")
    cards = [d["value"] for a in task.get("attachments", []) for d in a.get("details", []) if d.get("name") == "networkInterfaceId"]
    groups = [sorted(g["GroupId"] for g in i.get("Groups", []))
              for i in clients.ec2.describe_network_interfaces(NetworkInterfaceIds=cards)["NetworkInterfaces"]] if cards else []
    if not groups or any(g != sorted(settings["place"]["security_groups"]) for g in groups):
        raise Refused("the task is behind other rules of the network")
    registered = clients.ecs.describe_task_definition(taskDefinition=definition)["taskDefinition"]
    wrong = approver.definition_is(registered, name, settings, approval["digest"]["S"], program["role"])
    if wrong:
        raise Refused(f"the task's definition is not the reviewed program's: {wrong}")


def number_of(approval):
    """The new pair's number, as the owner approved it: digits and nothing else, since it goes into the session's policy."""
    said = approval["pair"]["N"]
    if not re.fullmatch(r"[1-9][0-9]{0,5}", said) or int(said) < 2:
        raise Refused("the new pair's number does not read")
    return said


def policy_for(purpose, end, folder, pair):
    file = "way" if purpose == "restore" and int(pair) >= approver.TRIES else purpose
    try:
        text = (folder / f"session-{file}.json").read_text().replace(END, iso(end)).replace(PAIR, pair)
    except OSError:
        raise Refused("there is no session policy for this purpose") from None
    if len(text) > POLICY_MAX:
        raise Refused("the session policy is too long")
    return text


def hand_out(event, function_arn, settings, clients, now, caller_task, folder):
    if not isinstance(event, dict) or set(event) != {"purpose", "code", "caller"}:
        raise Refused("the request does not read")
    purpose, code = event["purpose"], event["code"]
    if purpose not in approver.PURPOSES or not isinstance(code, str) or not re.fullmatch(f"[{approver.ALPHABET}]{{8}}", code):
        raise Refused("the request does not read")
    asked = hashlib.sha256(f"{purpose}\n{code}".encode()).hexdigest()
    headers = event["caller"]
    if not signed_request(headers) or headers[REQUEST_HEADER] != asked or headers["x-family-restore-purpose"] != purpose:
        raise Refused("what is asked for is not what was signed")
    try:
        arn = caller_task(event["caller"], purpose, function_arn, now)
    except caller.Refused as no:
        raise Refused(f"who is calling: {no}") from None
    # the made-up ones open nothing real, so they don't ask about the rules; anything else only while they are on
    since = None
    if purpose in approver.MADE_UP:
        if not settings.get("practice_role"):
            raise Refused("there is no role to practise with")
    else:
        since = rules(clients, settings, now)
        if since is None:
            raise Refused("while the rules are off only made-up copies are opened")

    # the one record for this task and purpose: there is nothing older to fall back to
    approval = clients.dynamodb.get_item(TableName=settings["approvals"], ConsistentRead=True, Key={
        "about": {"S": f"task#{arn}"}, "entry": {"S": f"approval#{purpose}"}}).get("Item")
    if not approval or approval["purpose"]["S"] != purpose or int(approval["made"]["N"]) > now or (
            since is not None and int(approval["made"]["N"]) <= since):
        raise Answer("none")
    number = approval["id"]["S"]
    if used(clients, settings, f"approval#{number}"):
        raise Answer("spent", number)
    if now - int(approval["made"]["N"]) >= LASTS:
        raise Answer("ended", number)
    # a signed question is good once: sent again within its minute it is another's
    signature = re.search(r"Signature=([^,\s]+)", headers["authorization"])
    if not signature:
        raise Refused("the request does not read")
    question = "request#" + hashlib.sha256(signature.group(1).encode()).hexdigest()
    if used(clients, settings, question):
        raise Refused("that signed request was used before")

    task = described(clients, settings, arn)
    name, program = program_of(settings, task["taskDefinitionArn"], purpose)
    if approval["program"]["S"] != name or approval["environment"]["S"] != approver.environment_of(name, settings):
        raise Refused("the approval is for another program or environment")
    # Before the code is looked at, so that nothing is spent on a number that is no good any more. The program says it in these words: take a new number.
    pair, given = number_of(approval), None
    if purpose == "restore":
        given = used(clients, settings, f"pair#{approval['environment']['S']}#{pair}")
        if given and (given["restore"]["S"] != approval["restore"]["S"] or now - int(given["at"]["N"]) >= NUMBER_LASTS):
            raise Answer("number", number)
    looked_at(clients, settings, task, approval, name, program)

    about = approver.image_about(name, approval["definition"]["S"], approval["digest"]["S"])
    times, withdrawn = approver.accepted_lines(clients, settings, about)
    if not times or withdrawn:
        raise Refused("this program is not accepted, or was withdrawn")
    made = [(int(e.split("#")[1]), e) for e in times]
    made = [(at, e) for at, e in made if at <= now + approver.CLOCKS]
    if not made:
        raise Refused("this program's acceptance is from a time still to come")
    if since is not None:
        made = [(at, e) for at, e in made if at > since]
        if not made:
            raise Refused("this program was accepted before the rules were on")
    if purpose == "trial":
        made = [(at, e) for at, e in made if now - at >= approver.WAIT]
        if not made:
            raise Refused("this program was accepted less than 24 hours ago")
    accepted = made[-1][1]

    if not hmac.compare_digest(approver.hashed(code, number), approval["code"]["S"]):
        clients.dynamodb.put_item(TableName=settings["uses"], ConditionExpression="attribute_not_exists(id)", Item={
            "id": {"S": f"approval#{number}"}, "at": {"N": str(int(now))}, "task": {"S": arn}, "how": {"S": "wrong code"}})
        clients.publish(f"Family recovery key ({settings['environment']}): a WRONG CODE from {arn}. That approval is spent.")
        raise Answer("wrong", number)

    # each made-up one has a line of its own: it must neither age a task's first real session nor hold up another's
    kind = f"{purpose}#" if purpose in approver.MADE_UP else ""
    restore = f"restore#{kind}{approval['environment']['S']}#{approval['restore']['S']}"
    before = used(clients, settings, restore)
    if before and before["task"]["S"] != arn and int(before["ends"]["N"]) > now:
        raise Refused(f"another task of this restore holds a session: stop it first ({before['task']['S']})")
    if not (before and before["task"]["S"] == arn):
        started = task.get("startedAt")
        if started is None or now - started.timestamp() > OLDEST:
            raise Refused("the task is too old for a first session: start a new one")

    end = int(now) + SESSION
    policy = policy_for(purpose, end, folder, pair)
    # the last thing before the message and the write: the rules are on now, not only when the statement was written
    if purpose not in approver.MADE_UP and check.rules_hold(clients.logs, {
            "LOG_GROUP": settings["log_group"], "KEPT_DAYS": settings["kept_days"]}) is not True:
        raise Refused("the organization's rules do not hold: the change they refuse went through")
    # told before anything is written: a use that nobody hears of doesn't happen
    clients.publish(f"{approver.headline(purpose, settings, int(pair))}: the session is being handed out.\n"
                    f"approval: {number[:8]}\n"
                    f"environment: {approval['environment']['S']}\nrestore: {approval['restore']['S']}\nnew pair: {pair}\npurpose: {purpose}\ntask: {arn}\nuntil: {iso(end)}"
                    + ("\nOpen the new pair only after that time: until then this session can still write its locks." if purpose == "restore" else ""))
    write(clients, settings, approval, about, accepted, number, arn, restore, before, question, now, end, given if purpose == "restore" else None)
    name_ = f"approval-{number}"
    role = settings["practice_role"] if purpose in approver.MADE_UP else settings["role"]
    # AWS's records then say which restore each use was for, and by which approval (scripts/family-recovery-key-say.py)
    session = clients.sts.assume_role(RoleArn=role, RoleSessionName=f"restore-{approval['restore']['S']}", SourceIdentity=name_,
                                      DurationSeconds=SESSION, Policy=policy)["Credentials"]
    # the program goes by both, the number that a person typed and this, and stops if they differ
    tries = {"try": int(pair) >= approver.TRIES} if purpose == "restore" else {}
    return {"status": "ok", **tries, "approval": number, "session": {"AccessKeyId": session["AccessKeyId"], "SecretAccessKey": session["SecretAccessKey"],
                                        "SessionToken": session["SessionToken"], "Expiration": iso(end)}}


def write(clients, settings, approval, about, accepted, number, arn, restore, before, question, now, end, given):
    """In one step: the approval is still the one read, the program still accepted, and no line of "uses" has changed. `given`: the line that says to which restore the pair's number went."""
    count = int(before["count"]["N"]) if before else 0
    line = {"id": {"S": restore}, "task": {"S": arn}, "approval": {"S": number},
            "first": before["first"] if before else {"N": str(int(now))}, "ends": {"N": str(end)}, "count": {"N": str(count + 1)}}
    as_read = {"ConditionExpression": "#c = :c", "ExpressionAttributeNames": {"#c": "count"},
               "ExpressionAttributeValues": {":c": {"N": str(count)}}} if before else {"ConditionExpression": "attribute_not_exists(id)"}

    def there(key, expression, **more):
        return {"ConditionCheck": {"TableName": settings["approvals"], "Key": key, "ConditionExpression": expression, **more}}

    pair = f"pair#{approval['environment']['S']}#{approval['pair']['N']}"
    pairs = [] if approval["purpose"]["S"] != "restore" else [
        {"ConditionCheck": {"TableName": settings["uses"], "Key": {"id": {"S": pair}}, "ConditionExpression": "#r = :r", "ExpressionAttributeNames": {"#r": "restore"},
                            "ExpressionAttributeValues": {":r": approval["restore"]}}} if given else
        {"Put": {"TableName": settings["uses"], "ConditionExpression": "attribute_not_exists(id)", "Item": {
            "id": {"S": pair}, "at": {"N": str(int(now))}, "restore": approval["restore"], "task": {"S": arn}}}}]

    try:
        clients.dynamodb.transact_write_items(TransactItems=[
            *pairs,
            there({"about": approval["about"], "entry": approval["entry"]}, "#i = :i", ExpressionAttributeNames={"#i": "id"},
                  ExpressionAttributeValues={":i": approval["id"]}),
            {"Put": {"TableName": settings["uses"], "ConditionExpression": "attribute_not_exists(id)", "Item": {
                "id": {"S": question}, "at": {"N": str(int(now))}, "task": {"S": arn}}}},
            there({"about": {"S": about}, "entry": {"S": accepted}}, "attribute_exists(about)"),
            there({"about": {"S": about}, "entry": {"S": "withdrawn"}}, "attribute_not_exists(about)"),
            {"Put": {"TableName": settings["uses"], "ConditionExpression": "attribute_not_exists(id)", "Item": {
                "id": {"S": f"approval#{number}"}, "at": {"N": str(int(now))}, "task": {"S": arn}, "how": {"S": "given"}}}},
            {"Put": {"TableName": settings["uses"], "Item": line, **as_read}},
        ])
    except Exception as error:
        if clients.code_of(error) == "TransactionCanceledException":
            raise Refused("something changed while this was being handed out") from None
        raise


def answer(event, function_arn, settings, clients, now, caller_task, folder, log=print):
    try:
        result = hand_out(event, function_arn, settings, clients, now, caller_task, folder)
    except Answer as said:
        log(json.dumps({"status": said.status, "approval": said.approval}))
        # a try with an approval that can't be used any more is told; waiting for one that isn't made yet is not
        if said.status in ("spent", "ended"):
            clients.publish(f"Family recovery key ({settings['environment']}): a request for the session found its approval {said.status}.")
        if said.status == "number":
            clients.publish(f"Family recovery key ({settings['environment']}): a request for the session was refused, since the new pair's number is no good any more: it was given to another restore, "
                            "or more than a day ago. Go on with a new pair and the next number.")
        return {"status": said.status, **({"approval": said.approval} if said.approval else {})}
    except Refused as no:
        log(json.dumps({"refused": str(no)}))
        # if this can't be told, the call fails, which is counted and alarmed
        clients.publish(f"Family recovery key ({settings['environment']}): a request for the session was REFUSED: {no}")
        return {"status": "refused"}
    log(json.dumps({"status": "ok"}))
    return result


def settings_of(env):
    return {**approver.settings_of(env), "uses": env["USES"], "role": env["RESTORE_ROLE"], "key": env["KEY"], "rules": env["RULES"],
            "place": json.loads(env["PLACE"]), "log_group": env["LOG_GROUP"], "kept_days": env["KEPT_DAYS"],
            "practice_role": env.get("PRACTICE_ROLE")}


class Clients(approver.Clients):
    def __init__(self, env):
        import boto3

        super().__init__(env)
        self.ssm, self.sts, self.ec2, self.logs = (boto3.client(n) for n in ("ssm", "sts", "ec2", "logs"))


def handler(event, context):
    import time

    return answer(event, context.invoked_function_arn, settings_of(os.environ), Clients(os.environ), time.time(), caller.task,
                  Path(__file__).parent)
