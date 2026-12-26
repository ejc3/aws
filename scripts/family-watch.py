"""family-watch: tells the owner, in one plain sentence, when a protection of Family's accounts is changed (family-watch.tf).

The organization's rules are what stops a key of Family's from being deleted or a copy of its database from leaving, whoever
administers the account. Taking one off is one call in the main account, and nothing said so before.

What arrives, by EventBridge:
  - CloudTrail's record of a change to an organization rule, of an account being moved or closed, or of the main account being given
    the root user's powers in the others, made in the main account. It is reported if it concerns one of Family's accounts, a group
    they are in, or the whole organization. So is a refused try, whose record often doesn't say for which account: then the message
    says so.
  - a probe that this function sends itself every hour along the same way. When it arrives, the function looks at everything it needs
    to report a change, reports what got stuck on the way, and only then counts the probe. An alarm notices when none is counted
    (family-watch.tf). The probe doesn't show that AWS still writes its records: other alarms watch the trail.

The message says who, what and when, and whether it was announced. An announcement is the parameter ANNOUNCED, which
scripts/family-announce.sh writes for at most two hours. "Expected" is only said of something that the jumpbox did in that time, and
never of an account being closed, moved or taken out, of a whole kind of rule being switched off, of the right to change the rules, or
of root's powers.
A call of the jumpbox's that failed for another reason than being refused changed nothing and is not reported: Terraform tries again.

Family's rules are the ones Terraform names in OURS. The words for one say what it is meant to do, and not that its text still does it.

If something about an event can't be looked up, the message goes out all the same and says less. A failed send raises, so Lambda
tries again and then keeps the event, and the next hourly run tries once more.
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
OURS = json.loads(os.environ.get("OURS", "{}") or "{}")  # {"<policy id>": "<name>"}: the rules made for Family's accounts
PEOPLE = json.loads(os.environ.get("PEOPLE", "{}") or "{}")  # {"<role name>": "the jumpbox"}
LONGEST = datetime.timedelta(hours=2)
PROBE = "family.watch"
QUEUES = json.loads(os.environ.get("QUEUES", "[]") or "[]")  # [[Region, URL]]: where an undelivered event waits
A_RULE = os.environ.get("A_RULE", "")  # one there is, to see that rules can be looked up
NEVER_EXPECTED = {"CloseAccount", "DeleteResourcePolicy", "DisablePolicyType", "EnableOrganizationsRootCredentialsManagement",
                  "EnableOrganizationsRootSessions", "MoveAccount", "PutResourcePolicy", "RemoveAccountFromOrganization"}
# Two calls in the main account without which nobody there can take on the root user's powers in another account.
ROOT_POWERS = {"EnableOrganizationsRootSessions": "to take on the root user's powers, from the main account, in",
               "EnableOrganizationsRootCredentialsManagement": "to manage, from the main account, how the root user signs in to"}
REFUSED = ("AccessDenied", "Unauthorized")
LATE = datetime.timedelta(hours=1)
UNSEEN = "an account that AWS's record doesn't name"
UTC = datetime.timezone.utc

# What each rule is for, after "the rule", by the end of its name. The longest that fits wins.
RULES = {
    "-guardrails": "about the basic limits (which Regions may be used, and no machine users)",
    "-recovery": "about what may be done in the second Region",
    "-recovery-ledger": "about which table the second Region may hold (the deletion list, or a lock table)",
    "-key-alarm-guard": "about who may silence the key alarm",
    "family-backup-erasure-ledger": "that the backup account copies no table but the list of deletions",
    "-key-broker-identity-guard": "about who may change the key service",
    "-key-broker-key-guard": "that nobody can delete or switch off the encryption keys",
    "-database-key-guard": "that nobody can delete or switch off the key that the database is stored under",
    "-key-copies-guard": "that nobody can read, remove or keep longer the copies of the encryption keys",
    "-recovery-key-guard": "that nobody can open the copies of the encryption keys without an approval",
    "-recovery-key-outsiders": "that nobody can change the key that opens the copies of the encryption keys",
    "-key-locks-guard": "that nobody can copy or empty the tables that lock the keys",
    "-key-locks-outsiders": "that no other account can reach the tables that lock the keys",
    "-mail-settings-guard": "that only a reviewed apply may change how mail is sent",
    "family-mail-keeps-no-copy": "that no copy of Family's mail may be kept or passed on",
    "-owner-sign-in": "that nobody can change your own sign-in for restores, or what it may do",
    "-restores": "about who may start a restore, and that you are told of each",
    "family-snapshots-stay": "that no copy of the database leaves the account",
    "family-backup-takes-no-snapshot": "that the backup account takes no copies of its own",
}


# A service that takes the call and doesn't answer must cost seconds: all lookups and the message fit in the function's two minutes.
PATIENCE = {"connect_timeout": 2, "read_timeout": 5, "retries": {"total_max_attempts": 2, "mode": "standard"}}


def client(service, region=None, **keys):
    import boto3  # lazily: the offline tests run without it
    from botocore.config import Config
    return boto3.client(service, region_name=region, config=Config(**PATIENCE), **keys)


def when(text):
    return datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00")).astimezone(UTC)


def clock(moment):
    try:
        import zoneinfo
        local, zone = moment.astimezone(zoneinfo.ZoneInfo("America/Los_Angeles")), "Pacific time"
    except Exception:  # noqa: BLE001 - no time zone data: say it in UTC
        local, zone = moment, "UTC"
    return f"{local:%A} {local.day} {local:%B} at {local:%H:%M} {zone}"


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
    """(what a rule is meant to do, in words; its name; whether it is one of Family's)."""
    name = OURS.get(policy)
    if name:
        fits = [end for end in RULES if name.endswith(end)]
        return (f"the rule {RULES[max(fits, key=len)]}" if fits else f'the rule "{name}"'), name, True
    try:
        name = org().describe_policy(PolicyId=policy)["Policy"]["PolicySummary"]["Name"]
        return f'a rule called "{name}"', name, False
    except Exception:  # noqa: BLE001 - gone, or not to be read: say less
        return "a rule", str(policy), False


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
        where = places([asked["targetId"]]) if asked.get("targetId") else UNSEEN
        if not where:
            return None
        text, known, _ = rule(asked.get("policyId"), org)
        if name == "DetachPolicy":
            return f"TOOK OFF {text}, from {where}", known
        return f"put {text} on {where} (known by its name: whether its text still says so wasn't checked)", known
    if name == "UpdatePolicy":
        text, known, ours = rule(asked.get("policyId"), org)
        try:
            pages = org().get_paginator("list_targets_for_policy").paginate(PolicyId=asked.get("policyId"))
            ids = [t["TargetId"] for page in pages for t in page["Targets"]]
        except Exception:  # noqa: BLE001 - better one message too many
            return f"rewrote {text}; we couldn't look up for which accounts it holds", known
        where = places(ids)
        if not where and not ours:
            return None
        holds = f"holds for {where}" if where else "is on none of Family's accounts right now" if ids else "is on no account right now"
        return f"rewrote {text}, which {holds}", known
    if name in ("EnablePolicyType", "DisablePolicyType"):
        kind = str(asked.get("policyType") or "")
        did = "SWITCHED OFF a whole kind of rule for" if name == "DisablePolicyType" else "switched on a kind of rule for"
        return f"{did} every account, Family's among them", kind
    if name in ("MoveAccount", "RemoveAccountFromOrganization", "CloseAccount"):
        where = places([asked["accountId"]]) if asked.get("accountId") else UNSEEN
        if not where:
            return None
        did = {"MoveAccount": "moved {} to another group, where other rules may hold",
               "RemoveAccountFromOrganization": "TOOK {} OUT of the organization, so none of its rules hold there",
               "CloseAccount": "CLOSED {}"}[name]
        return did.format(where), name
    if name in ("PutResourcePolicy", "DeleteResourcePolicy"):
        return "changed who else may change the rules for every account, Family's among them", name
    if name in ROOT_POWERS:
        return f"made it possible {ROOT_POWERS[name]} every account of the organization, Family's among them", name
    return f"did something to the organization that this check doesn't know ({name})", str(name)


def announced(moment, ssm):
    """What somebody had said, by then, would happen at this moment; None if nobody did. Raises if that can't be read. The parameter's history is read, since the event comes
    some minutes after the call, and a newer announcement may be there by now."""
    pages = ssm().get_paginator("get_parameter_history").paginate(Name=ANNOUNCED)
    said = [v for page in pages for v in page["Parameters"] if v["LastModifiedDate"].astimezone(UTC) <= moment]
    try:
        value = json.loads(max(said, key=lambda v: v["Version"])["Value"])
        start, end = when(value["from"]), when(value["until"])
        if start <= moment <= end and end - start <= LONGEST and str(value["what"]).strip():
            return str(value["what"]).strip()[:200]
    except (KeyError, TypeError, ValueError):  # none by then, or none that makes sense: nobody announced it
        pass
    return None


def applier(identity):
    """The jumpbox, which is what applies a reviewed change."""
    issuer = (((identity or {}).get("sessionContext") or {}).get("sessionIssuer") or {}).get("userName")
    return issuer in PEOPLE


# The subject, which may be all that somebody reads on a phone: what happened, and the same after "a try to".
HEADLINES = {
    "AttachPolicy": ("a rule was put on", "put a rule on"),
    "DetachPolicy": ("a rule was taken off", "take a rule off"),
    "UpdatePolicy": ("a rule was rewritten", "rewrite a rule"),
    "EnablePolicyType": ("a kind of rule was switched on", "switch on a kind of rule"),
    "DisablePolicyType": ("a whole kind of rule was switched off", "switch off a whole kind of rule"),
    "MoveAccount": ("an account was moved", "move an account"),
    "RemoveAccountFromOrganization": ("an account was taken out", "take an account out"),
    "CloseAccount": ("an account was closed", "close an account"),
    "PutResourcePolicy": ("who may change the rules was changed", "change who may change the rules"),
    "DeleteResourcePolicy": ("who may change the rules was changed", "change who may change the rules"),
    "EnableOrganizationsRootSessions": ("root's powers were opened", "open root's powers"),
    "EnableOrganizationsRootCredentialsManagement": ("root's powers were opened", "open root's powers"),
}


def plain(text):
    """Somebody's words as SNS takes them in a subject: one line of printable ASCII. With anything else in it nothing would be sent."""
    return " ".join(re.sub(r"[^ -~]+", " ", text.encode("ascii", "replace").decode()).split())


def headline(detail, error, refused):
    """What happened and to which of Family's accounts, if the record names one, for the subject."""
    name, asked = detail.get("eventName"), detail.get("requestParameters") or {}
    target = str(asked.get("targetId" if name in ("AttachPolicy", "DetachPolicy") else "accountId") or "")
    where = f"Family {FAMILY[target]}" if target in FAMILY else "Family"
    done, tried_to = HEADLINES.get(name, ("something was changed", "change something"))
    about_one = name in ("AttachPolicy", "DetachPolicy", "MoveAccount", "RemoveAccountFromOrganization", "CloseAccount")
    every = " every account" if target.startswith("r-") else " (AWS doesn't say where)" if about_one and not target else ""
    if error:
        return f"{where}: a {'refused' if refused else 'failed'} try to {tried_to}{every}"
    return f"{where}: {done}{every}"


def message(detail, org, ssm, now=None):
    done = change(detail, org)
    if not done:
        return None
    text, known = done
    moment, error, actor = when(detail["eventTime"]), str(detail.get("errorCode") or ""), who(detail.get("userIdentity"))
    refused = any(word in error for word in REFUSED)
    if error and not refused and applier(detail.get("userIdentity")):
        return None
    if error:
        said = f"{actor} tried to {tried(text)}, {clock(moment)}, and " + ("AWS refused it." if refused else "it didn't work.")
    else:
        said = f"{actor} {text}, {clock(moment)}."
    late = (now or datetime.datetime.now(UTC)) - moment > LATE
    if late:
        said = f"THIS MESSAGE IS LATE: it got stuck on the way. {said}"
    thing = ("LATE: " if late else "") + headline(detail, error, refused)
    try:
        plan, unread = announced(moment, ssm), False
    except Exception:  # noqa: BLE001 - say that, and not that nobody did
        plan, unread = None, True
    if unread:
        subject = f"{thing}. Announced? Not known"
        verdict = "We couldn't check whether this was announced. If you don't know why it happened, have it looked into now."
    elif plan and applier(detail.get("userIdentity")) and not error and detail["eventName"] not in NEVER_EXPECTED:
        # What was announced beside what was done, since nothing here compares the two: that is for whoever reads it.
        subject, verdict = f"{thing}. Announced: {plain(plan)}", f"Expected: {plan}"
        subject = subject if len(subject) <= 99 else subject[:96] + "..."
    else:
        subject = f"{thing}, and " + ("not as announced" if plan else "nobody announced it")
        verdict = "NOBODY ANNOUNCED THIS. If you don't know why it happened, have it looked into now."
        if plan:
            verdict += f" Something else was announced for that time: {plan}"
    record = f"For whoever looks into it: {detail.get('eventName')} {known}, event {detail.get('eventID')}."
    return subject, f"{said}\n\n{verdict}\n\n{record}"


def tried(text):
    """The same words after "tried to"."""
    for past, now in (("TOOK", "take"), ("SWITCHED", "switch"), ("CLOSED", "close"), ("switched", "switch"), ("rewrote", "rewrite"),
                      ("moved", "move"), ("changed", "change"), ("made", "make"), ("did", "do")):
        if re.match(rf"{past}\b", text):
            return (now + text[len(past):]).replace("OFF", "off").replace(" OUT ", " out ")
    return text  # "put" is the same


def report(event, make):
    """Raises only if the message can't be sent. What can't be put into words is reported as that."""
    detail = event.get("detail") if isinstance(event.get("detail"), dict) else {}
    try:
        out = message(detail, lambda: make("organizations"), lambda: make("ssm"))
    except Exception as error:  # noqa: BLE001
        print(json.dumps({"undescribed": detail.get("eventName"), "event": detail.get("eventID"), "why": type(error).__name__}))
        out = ("Family: something changed that we can't describe",
               "Something was changed in the organization's rules, and this check couldn't put it into words. Have it looked into now.\n\n"
               f"For whoever looks into it: {detail.get('eventName')}, event {detail.get('eventID') or event.get('id')}.")
    if not out:
        return "not reported"
    make("sns").publish(TopicArn=TOPIC, Subject=out[0][:99], Message=out[1])
    print(json.dumps({"reported": detail.get("eventName"), "event": detail.get("eventID")}))
    return "reported"


def why(error):
    """For the log: the kind of error and AWS's code for it. Never its text, which may hold a key, a token or an address.
    family-watch-accounts.py uses this too."""
    code = str((getattr(error, "response", None) or {}).get("Error", {}).get("Code") or "")
    return f"{type(error).__name__} {code[:60]}".strip()


def ready(make):
    """Raises unless everything a report needs answers now."""
    make("sns").get_topic_attributes(TopicArn=TOPIC)
    make("ssm").get_parameter_history(Name=ANNOUNCED, MaxResults=1)
    organizations = make("organizations")
    try:
        organizations.describe_policy(PolicyId=A_RULE)
        organizations.list_targets_for_policy(PolicyId=A_RULE, MaxResults=1)
    except Exception as error:  # noqa: BLE001
        if (getattr(error, "response", None) or {}).get("Error", {}).get("Code") != "PolicyNotFoundException":
            raise  # that the rule is gone is an answer


def unstick(make):
    """Reports what EventBridge couldn't deliver, or this function couldn't send before. Each goes once it is sent. One that can't be
    sent holds up no other; it stays, and so the probe doesn't count."""
    failed = 0
    for region, url in QUEUES:
        queue = make("sqs", region)
        for _ in range(10):
            # with a wait SQS asks all its servers; without one it may say that there is nothing when there is
            waiting = queue.receive_message(QueueUrl=url, MaxNumberOfMessages=10, VisibilityTimeout=180, WaitTimeSeconds=2).get("Messages") or []
            for one in waiting:
                try:
                    body = json.loads(one["Body"])
                    event = body.get("requestPayload") or body  # Lambda keeps the event in an envelope, EventBridge as it was
                except (AttributeError, ValueError):
                    event = {"id": one.get("MessageId")}
                try:
                    if event.get("source") != PROBE and not event.get("probe"):
                        report(event, make)
                    queue.delete_message(QueueUrl=url, ReceiptHandle=one["ReceiptHandle"])
                except Exception as error:  # noqa: BLE001
                    failed += 1
                    print(json.dumps({"stuck": one.get("MessageId"), "why": type(error).__name__}))
            if not waiting:
                break
    if failed:
        raise RuntimeError(f"{failed} changes still can't be reported")


def handler(event, _context=None, make=client):
    """A probe that fails is only written to the log: it isn't counted, and that is what the alarm sees."""
    try:
        if event.get("probe"):
            answer = make("events", PROBE_REGION).put_events(Entries=[{"Source": PROBE, "DetailType": "probe", "Detail": "{}"}])
            return "probe not taken" if answer.get("FailedEntryCount") else "probe sent"
        if event.get("source") == PROBE:
            try:
                unstick(make)  # first: a report goes out with less while a lookup fails
            finally:
                ready(make)
            make("cloudwatch").put_metric_data(Namespace="Family/Watch", MetricData=[{"MetricName": "ProbeArrived", "Value": 1, "Unit": "Count"}])
            return "probe counted"
    except Exception as error:  # noqa: BLE001
        print(json.dumps({"probe": "failed", "why": why(error)}))
        return "probe failed"
    return report(event, make)
