"""Each hour: do the two organization rules on Family's recovery key really hold, and did only the functions write the two tables?

It asks for one harmless change that its own rights allow and the rules refuse: the hand-out's log is to be kept as long as it is
already kept. If AWS refuses because of an organization rule, the rules are on. It also reads the statement that the functions go by, and looks
in the tables for entries that no function could have written yet.

It changes nothing, and has no message of its own. Anything found, and anything it couldn't tell, makes the run fail, and
alarms.tf tells the owner of a failed run. What it found stands in its log, without an id or a code.
"""

from datetime import datetime, timezone
import json
import os

SLACK = 60  # seconds that two of AWS's clocks may be apart


def at(text):
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def code_of(error):
    return getattr(error, "response", {}).get("Error", {}).get("Code")


def statement(ssm, settings, now):
    """What the hand-out is told about the rules: "on" or "off" (or None) and what is wrong with it."""
    try:
        said = json.loads(ssm.get_parameter(Name=settings["RULES"])["Parameter"]["Value"])
    except Exception as error:
        if code_of(error) == "ParameterNotFound":
            return None, ["the statement about the rules is missing: nothing can be handed out"]
        return None, [f"the statement about the rules could not be read ({type(error).__name__})"]
    try:
        for name, value in (("v", 1), ("environment", settings["ENVIRONMENT"]), ("account", settings["ACCOUNT"]), ("key", settings["KEY"])):
            if said[name] != value:
                return None, [f"the statement about the rules is about another {name}"]
        good = at(said["written_at"]) <= now + SLACK and (said["since"] is None if said["rules"] == "off" else said["rules"] == "on" and at(said["since"]) <= now)
    except (KeyError, TypeError, ValueError):
        good = False
    return (said["rules"], []) if good else (None, ["the statement about the rules doesn't read"])


def rules_hold(logs, settings):
    """True if an organization rule refused the change, False if the change went through."""
    try:
        logs.put_retention_policy(logGroupName=settings["LOG_GROUP"], retentionInDays=int(settings["KEPT_DAYS"]))
    except Exception as error:
        # AWS says which kind of policy refused. A refusal for any other reason tells nothing about the rules.
        if code_of(error) == "AccessDeniedException" and "explicit deny in a service control policy" in str(error):
            return True
        raise RuntimeError(f"the change was refused for another reason ({code_of(error) or type(error).__name__})") from None
    return False


def everything(dynamodb, table):
    more = {}
    while True:
        page = dynamodb.scan(TableName=table, ConsistentRead=True, **more)
        yield from page["Items"]
        if not page.get("LastEvaluatedKey"):
            return
        more = {"ExclusiveStartKey": page["LastEvaluatedKey"]}


def strangers(dynamodb, settings, now):
    """Entries that no function has written: from a time still to come, or in a form that neither writes."""
    def number(item, name):
        return int(item[name]["N"])

    found, approvals = 0, set()
    # The uses first: each one's approval was there before it, so a hand-out during the look is not taken for a stranger.
    uses = list(everything(dynamodb, settings["USES"]))
    for item in everything(dynamodb, settings["APPROVALS"]):
        try:
            about, entry = item["about"]["S"], item["entry"]["S"]
            ours = (about.startswith("image#") and entry in ("accepted", "withdrawn")) or (about.startswith("task#") and entry.startswith("approval#"))
            if entry.startswith("approval#"):
                approvals.add(entry)
            found += not ours or number(item, "made") > now + SLACK
        except (KeyError, TypeError, ValueError):
            found += 1
    for item in uses:
        try:
            key = item["id"]["S"]
            if key.startswith("approval#"):
                found += key not in approvals or item["how"]["S"] not in ("given", "wrong code") or number(item, "at") > now + SLACK
            else:
                found += not key.startswith("restore#") or f"approval#{item['approval']['S']}" not in approvals or number(item, "first") > now + SLACK
        except (KeyError, TypeError, ValueError):
            found += 1
    return found


def look(clients, settings, now):
    says, found = statement(clients["ssm"], settings, now)
    try:
        hold = rules_hold(clients["logs"], settings)
        if says == "on" and not hold:
            found.append("the rules are said to be on, and don't hold")
        if says == "off" and hold:
            found.append("the rules hold, and are said to be off: only a trial can be handed out")
        if settings["EXPECTED"] == "on" and (says == "off" or not hold):
            found.append("the rules are off")
    except Exception as error:
        found.append(f"whether the rules hold can't be told: {error}")
    try:
        odd = strangers(clients["dynamodb"], settings, now)
        if odd:
            found.append(f"{odd} entries in the tables were written by no function")
    except Exception as error:
        found.append(f"the tables could not be read ({type(error).__name__})")
    return found


def handler(event, context):
    import time

    import boto3

    found = look({name: boto3.client(name) for name in ("ssm", "logs", "dynamodb")}, os.environ, time.time())
    print(json.dumps({"found": found}))
    if found:
        raise RuntimeError(f"{len(found)} found: see the line above")
