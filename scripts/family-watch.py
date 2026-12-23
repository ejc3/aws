"""family-watch: tells the owner, in one plain sentence, when a protection of Family's accounts is changed (family-watch.tf).

The organization's rules are what stops a key of Family's from being deleted or a copy of its database from leaving, whoever
administers the account. Taking one off is one call in the main account, and nothing said so before.

What arrives, by EventBridge:
  - CloudTrail's record of a change to an organization rule, or of an account being moved or closed. It is reported if it
    concerns one of Family's accounts, a group they are in, or the whole organization. A refused try is reported too.
  - a probe that this function sends itself every hour along the same way. Its arrival is counted, and an alarm notices
    when none arrives (family-watch.tf).

The message says who, what and when, and whether somebody said beforehand that this would happen: an announcement is the
parameter ANNOUNCED, which scripts/family-announce.sh writes for at most two hours. Without one it says "Nobody announced this".

If something about an event can't be looked up, the message goes out all the same and says less. A failed send raises, so Lambda
tries again and then keeps the event in a queue that has an alarm.
"""

import datetime
import json
import os
import re

TOPIC = os.environ.get("SNS_TOPIC_ARN", "")
ANNOUNCED = os.environ.get("ANNOUNCED_PARAMETER", "")
PROBE_REGION = os.environ.get("PROBE_REGION", "us-east-1")
# {"<account or group id>": "production"}; the root counts as every account
FAMILY = json.loads(os.environ.get("FAMILY", "{}") or "{}")
PEOPLE = json.loads(os.environ.get("PEOPLE", "{}") or "{}")  # {"<role name>": "the jumpbox"}
LONGEST = datetime.timedelta(hours=2)
PROBE = "family.watch"
UTC = datetime.timezone.utc

# What each rule is for, after "the rule", by the end of its name. The longest that fits wins.
RULES = {
    "-guardrails": "about the basic limits (which Regions may be used, and no machine users)",
    "-recovery": "about what may be done in the second Region",
    "-recovery-ledger": "about the second copy of the deletion list",
    "family-backup-erasure-ledger": "that the list of deletions can't be changed",
    "-key-broker-identity-guard": "about who may change the key service",
    "-key-broker-key-guard": "that nobody can delete or switch off the encryption keys",
    "-key-locks-guard": "that nobody can copy or empty the tables that lock the keys",
    "-key-locks-outsiders": "that no other account can reach the tables that lock the keys",
    "family-snapshots-stay": "that no copy of the database leaves the account",
    "family-backup-takes-no-snapshot": "that the backup account takes no copies of its own",
}


def client(service, region=None):
    import boto3  # lazily: the offline tests run without it
    return boto3.client(service, region_name=region) if region else boto3.client(service)


def when(text):
    return datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00")).astimezone(UTC)


def clock(moment):
    try:
        import zoneinfo
        local = moment.astimezone(zoneinfo.ZoneInfo("America/Los_Angeles"))
        return f"{local:%A} at {local:%H:%M} Pacific time"
    except Exception:  # noqa: BLE001 - no time zone data: say it in UTC
        return f"{moment:%A} at {moment:%H:%M} UTC"


def who(identity):
    """A name a person knows, for whoever made the call."""
    identity = identity or {}
    if identity.get("type") == "Root":
        return "Somebody signed in as the main account's root user"
    issuer = ((identity.get("sessionContext") or {}).get("sessionIssuer") or {}).get("userName")
    if issuer in PEOPLE:
        name = PEOPLE[issuer]
        return name[0].upper() + name[1:]
    if issuer and issuer.startswith("AWSReservedSSO_"):
        return "Somebody signed in to AWS's website"
    if issuer or identity.get("userName"):
        return f"Somebody using \"{issuer or identity['userName']}\""
    if identity.get("invokedBy") or identity.get("type") == "AWSService":
        return "AWS itself"
    return "Somebody we can't name"


def rule(policy, org):
    """What a rule is for, in words, and its name for whoever looks into it."""
    try:
        name = org().describe_policy(PolicyId=policy)["Policy"]["PolicySummary"]["Name"]
    except Exception:  # noqa: BLE001 - gone, or not to be read: say less
        return "a rule", str(policy)
    fits = [end for end in RULES if name.endswith(end)]
    return (f"the rule {RULES[max(fits, key=len)]}" if fits else "a rule"), name


def places(ids):
    """The names of Family's accounts among these, or every account for the root. Empty: none of them."""
    if any(str(i).startswith("r-") for i in ids):
        return "every account, Family's among them"
    names = sorted({FAMILY[i] for i in ids if i in FAMILY})
    return " and ".join(f"Family's {n} account" for n in names)


def change(detail, org):
    """(what was done, its technical name), or None if it isn't Family's concern."""
    name, asked = detail.get("eventName"), detail.get("requestParameters") or {}
    if name in ("AttachPolicy", "DetachPolicy"):
        where = places([asked.get("targetId")])
        if not where:
            return None
        text, known = rule(asked.get("policyId"), org)
        return (f"put {text} on {where}" if name == "AttachPolicy" else f"TOOK OFF {text}, from {where}"), known
    if name == "UpdatePolicy":
        try:
            pages = org().get_paginator("list_targets_for_policy").paginate(PolicyId=asked.get("policyId"))
            where = places([t["TargetId"] for page in pages for t in page["Targets"]])
        except Exception:  # noqa: BLE001 - better one message too many
            where = "accounts we couldn't look up"
        if not where:
            return None
        text, known = rule(asked.get("policyId"), org)
        return f"rewrote {text}, which holds for {where}", known
    if name in ("EnablePolicyType", "DisablePolicyType"):
        kind = str(asked.get("policyType") or "")
        did = "SWITCHED OFF a whole kind of rule for" if name == "DisablePolicyType" else "switched on a kind of rule for"
        return f"{did} every account, Family's among them", kind
    if name in ("MoveAccount", "RemoveAccountFromOrganization", "CloseAccount"):
        where = places([asked.get("accountId")])
        if not where:
            return None
        did = {"MoveAccount": "moved {} to another group, where other rules may hold",
               "RemoveAccountFromOrganization": "TOOK {} OUT of the organization, so none of its rules hold there",
               "CloseAccount": "CLOSED {}"}[name]
        return did.format(where), name
    if name == "LeaveOrganization":
        where = places([detail.get("recipientAccountId"), (detail.get("userIdentity") or {}).get("accountId")])
        return (f"TOOK {where} OUT of the organization, so none of its rules hold there", name) if where else None
    if name in ("RegisterDelegatedAdministrator", "PutResourcePolicy", "DeleteResourcePolicy"):
        return "changed who else may change the rules for every account, Family's among them", name
    return f"did something to the organization that this check doesn't know ({name})", str(name)


def announced(moment, ssm):
    """What somebody said beforehand would happen now, or None."""
    try:
        value = json.loads(ssm().get_parameter(Name=ANNOUNCED)["Parameter"]["Value"])
        start, end = when(value["from"]), when(value["until"])
        if start <= moment <= end and end - start <= LONGEST and str(value["what"]).strip():
            return str(value["what"]).strip()[:200]
    except Exception:  # noqa: BLE001 - none, or none that can be read: then nobody announced it
        pass
    return None


def message(detail, org, ssm):
    done = change(detail, org)
    if not done:
        return None
    text, known = done
    moment = when(detail["eventTime"])
    if detail.get("errorCode"):
        said = f"{who(detail.get('userIdentity'))} tried to {tried(text)}, {clock(moment)}, and AWS refused it."
    else:
        said = f"{who(detail.get('userIdentity'))} {text}, {clock(moment)}."
    plan = announced(moment, ssm)
    if plan:
        subject, verdict = "Family: a protection changed, as expected", f"Expected: {plan}"
    else:
        subject = "Family: a protection changed. Nobody announced this"
        verdict = "NOBODY ANNOUNCED THIS. If you don't know why it happened, have it looked into now."
    if detail.get("errorCode"):
        subject = subject.replace("a protection changed", "a try to change a protection")
    record = f"For whoever looks into it: {detail.get('eventName')} {known}, event {detail.get('eventID')}."
    return subject, f"{said}\n\n{verdict}\n\n{record}"


def tried(text):
    """The same words after "tried to"."""
    for past, now in (("TOOK", "take"), ("SWITCHED", "switch"), ("CLOSED", "close"), ("switched", "switch"), ("rewrote", "rewrite"),
                      ("moved", "move"), ("changed", "change"), ("did", "do")):
        if re.match(rf"{past}\b", text):
            return (now + text[len(past):]).replace("OFF", "off").replace(" OUT ", " out ")
    return text  # "put" is the same


def handler(event, _context=None, make=client):
    if event.get("probe"):
        entry = {"Source": PROBE, "DetailType": "probe", "Detail": "{}"}
        answer = make("events", PROBE_REGION).put_events(Entries=[entry])
        if answer.get("FailedEntryCount"):
            raise RuntimeError("the probe was not taken")
        return "probe sent"
    if event.get("source") == PROBE:
        make("cloudwatch").put_metric_data(Namespace="Family/Watch", MetricData=[{"MetricName": "ProbeArrived", "Value": 1, "Unit": "Count"}])
        return "probe arrived"
    out = message(event["detail"], lambda: make("organizations"), lambda: make("ssm"))
    if not out:
        return "not Family's"
    make("sns").publish(TopicArn=TOPIC, Subject=out[0][:100], Message=out[1])
    print(json.dumps({"reported": event["detail"].get("eventName"), "event": event["detail"].get("eventID")}))
    return "reported"
