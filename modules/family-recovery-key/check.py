"""Each hour: do the two organization rules on Family's recovery key really hold, and did only the functions write the two tables?

It asks for one harmless change that its own rights allow and the rules refuse: the hand-out's log is to be kept as long as it is
already kept. If AWS refuses because of an organization rule, the rules are on. It also reads the statement that the functions go by, and looks
in the tables for entries that no function could have written yet.

And while the rules are on, it looks when a copy was last opened. After fifteen days without one it says so, and then daily.

It knows one rule of the two: the account's. The one on the key itself can't be tried from in here, since the account's refuses first; that
one of them was taken off is told by family-watch.tf.

If the rules don't hold, it takes away the statement that the release checks read, should an apply have left it. While they do, they refuse it
that. It changes nothing else, and has no message of its own. What it found goes into its log as numbers, without an id or a code, and alarms.tf tells
the owner: that the rules are off, and that something is wrong, each on its own and again every hour, so that the one never hides the other.

Asked with {"tables_after": <seconds>} it looks at the tables alone, and says how many entries are strange or later than that moment
(scripts/family-recovery-key-say.py, before it says that the rules are on).
"""

from datetime import datetime, timezone
import json
import os

SLACK = 60  # seconds that two of AWS's clocks may be apart
HOUR = 3600
DAY = 24 * HOUR
OPENED_EVERY = 15 * DAY  # a copy is opened every two weeks, and this is a day more. The one opened last is kept for 20 days, counted from its own date, so 4 are left at most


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


def last_opened(ssm, settings, now):
    """When this key last opened a copy, by the statement that scripts/family-recovery-key-say.py makes from AWS's own record. With none, or one that is about
    something else, doesn't read, is from before the rules or from a time still to come, it is since when the rules are on. So a wrong one never quiets this for longer."""
    since = at(json.loads(ssm.get_parameter(Name=settings["RULES"])["Parameter"]["Value"])["since"])
    try:
        said = json.loads(ssm.get_parameter(Name=settings["READY"])["Parameter"]["Value"])
    except ValueError:
        return since
    except Exception as error:
        if code_of(error) == "ParameterNotFound":
            return since
        raise
    try:
        ours = (said["v"], said["environment"], said["account"], said["key"]) == (1, settings["ENVIRONMENT"], settings["ACCOUNT"], settings["KEY"])
        opened = at(said["opened"])
    except (KeyError, TypeError, ValueError):
        return since
    return opened if ours and since < opened <= now + SLACK else since


def unopened(ssm, settings, now):
    """Told in the first two looks after fifteen days without an opening, and then in two each day: a copy that can't be opened shows only when somebody opens
    one, and the last good one is deleted after 11 days."""
    late = now - last_opened(ssm, settings, now) - OPENED_EVERY
    if late < 0 or late % DAY >= 2 * HOUR + 5 * SLACK:  # two looks a day, so that one may fail
        return []
    return [f"no copy of the keys was opened for {int((late + OPENED_EVERY) // DAY)} days"]


def take_back(ssm, settings):
    """The release checks must not read that the key opened something under rules that are gone."""
    try:
        stands = "opened" in ssm.get_parameter(Name=settings["READY"])["Parameter"]["Value"]
    except Exception as error:
        if code_of(error) == "ParameterNotFound":
            return
        raise
    if stands:
        ssm.put_parameter(Name=settings["READY"], Type="String", Overwrite=True, Value=json.dumps({"v": 1, "being": "looked at"}))


def everything(dynamodb, table):
    more = {}
    while True:
        page = dynamodb.scan(TableName=table, ConsistentRead=True, **more)
        yield from page["Items"]
        if not page.get("LastEvaluatedKey"):
            return
        more = {"ExclusiveStartKey": page["LastEvaluatedKey"]}


def strangers(dynamodb, settings, latest):
    """Entries that no function has written: from a time after `latest`, or in a form that neither writes."""
    def number(item, name):
        return int(item[name]["N"])

    found = 0
    for item in everything(dynamodb, settings["APPROVALS"]):
        try:
            about, entry = item["about"]["S"], item["entry"]["S"]
            made = number(item, "made")
            ours = (entry in (f"accepted#{made:010d}", "withdrawn") if about.startswith("image#") else about.startswith("task#") and entry.startswith("approval#"))
            found += not ours or made > latest
        except (KeyError, TypeError, ValueError):
            found += 1
    # A use whose approval isn't there is nothing strange: a later approval for the same step takes the place of the earlier one.
    for item in everything(dynamodb, settings["USES"]):
        try:
            kind = item["id"]["S"].split("#")[0]
            if kind == "approval":
                found += item["how"]["S"] not in ("given", "wrong code") or number(item, "at") > latest
            elif kind == "restore":
                found += number(item, "first") > latest or number(item, "ends") > latest + 3600
            else:
                found += kind != "request" or number(item, "at") > latest
        except (KeyError, TypeError, ValueError):
            found += 1
    return found


def look(clients, settings, now):
    """(whether the rules are off and were on before, what else is wrong)."""
    says, found = statement(clients["ssm"], settings, now)
    off = settings["EXPECTED"] == "on" and says == "off"
    try:
        hold = rules_hold(clients["logs"], settings)
        off = off or settings["EXPECTED"] == "on" and not hold
        if says == "on" and not hold:
            found.append("the rules are said to be on, and don't hold")
        if says == "off" and hold:
            found.append("the rules hold, and are said to be off: only made-up copies are opened")
    except Exception as error:
        hold = None
        found.append(f"whether the rules hold can't be told: {error}")
    try:
        if hold is False:
            take_back(clients["ssm"], settings)
    except Exception as error:
        found.append(f"the release checks may still read that all is well ({code_of(error) or type(error).__name__})")
    try:
        if says == "on":  # before that only made-up copies are opened
            found += unopened(clients["ssm"], settings, now)
    except Exception as error:
        found.append(f"when a copy was last opened can't be told ({code_of(error) or type(error).__name__})")
    try:
        odd = strangers(clients["dynamodb"], settings, now + SLACK)
        if odd:
            found.append(f"{odd} entries in the tables were written by no function")
    except Exception as error:
        found.append(f"the tables could not be read ({type(error).__name__})")
    return off, found


def handler(event, context):
    import time

    import boto3

    clients, now = {name: boto3.client(name) for name in ("ssm", "logs", "dynamodb")}, time.time()
    if isinstance(event, dict) and "tables_after" in event:
        return {"entries": strangers(clients["dynamodb"], os.environ, float(event["tables_after"]))}
    off, found = look(clients, os.environ, now)
    # CloudWatch reads the numbers from the printed line (embedded metric format). A run that fails prints none, and the third alarm misses it.
    print(json.dumps({
        "_aws": {"Timestamp": int(now * 1000), "CloudWatchMetrics": [{"Namespace": "Family/RecoveryKey", "Dimensions": [["Environment"]],
                                                                      "Metrics": [{"Name": name} for name in ("RulesOff", "Wrong")]}]},
        "Environment": os.environ["ENVIRONMENT"], "RulesOff": int(off), "Wrong": len(found), "found": found}))
    return {"off": off, "found": len(found)}
