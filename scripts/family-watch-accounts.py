"""family-watch-accounts: tells the owner, in one plain sentence, what is done inside Family's production and backup accounts.

family-watch watches the organization's rules from outside. This reads what AWS records inside the two accounts
(family-watch-accounts.tf), from the organization's trail, each file as it arrives, and reports:

  1. any change in IAM: the roles, what they may do, and the ways to sign in;
  2. anybody taking on one of the roles that apply, unless it is the jumpbox's role on one of the jumpboxes;
  3. anything the account's root user does, any sign-in to AWS's website, and leaving the organization or closing the account;
  4. any change to the mail service (never a send);
  5. any change to CloudTrail, which is what writes these records.
Refused tries at these are reported too. Reading is never reported, nor what an AWS service does by itself (except 3). A service
that acts with a person's session (CloudFormation, say) is that person acting, and is reported.

The changes (1, 4, 5) that an applying role made are kept in a table and go out as ONE message for each account, once nothing new
has come for 15 minutes (or after an hour, so that a steady trickle can't hold it back). It says "Expected" only if every change
falls in a time that scripts/family-announce.sh named. Everything else goes at once, a message each, and is never "Expected".

An applying role's name doesn't say who used it. So each time the jumpbox takes one of them, the session is noted (a digest of
its access key's id, for a day), and only changes made in a noted session are an apply's. The others go in a message of their
own, never "Expected". Records arrive in any order, so this is decided when the message is sent.

A record can arrive twice. Each event's id is remembered for a day, only after its message was sent. A send that fails raises:
Lambda tries again, then the event waits in this function's own queue, which is tried every hour.

Once a day it also looks into the production and staging accounts for mail copies being kept (family-watch-accounts.tf has the
policy that refuses turning that on).

family-watch.py comes in the same zip as family_watch: who, clock, announced and the rest are its own.
"""

import datetime
import gzip
import hashlib
import json
import os
import urllib.parse

import family_watch as watch

TOPIC = os.environ.get("SNS_TOPIC_ARN", "")
ACCOUNTS = json.loads(os.environ.get("ACCOUNTS", "{}") or "{}")  # {"<account id>": "production"}
APPLIERS = json.loads(os.environ.get("APPLIERS", "{}") or "{}")  # {"production": ["<role name>", ...]}
JUMPBOX_ID = os.environ.get("JUMPBOX_ID", "")  # the unique id of the jumpboxes' role
JUMPBOXES = json.loads(os.environ.get("JUMPBOXES", "[]") or "[]")  # their instance ids: the role's session names there
READERS = json.loads(os.environ.get("MAIL_READERS", "{}") or "{}")  # {"production": "<role to look with>"}
MAIL_REGION = os.environ.get("MAIL_REGION", "")
TABLE = os.environ.get("TABLE", "")
FAILED = os.environ.get("FAILED_QUEUE", "")
QUIET = datetime.timedelta(minutes=15)
LONGEST_WAIT = datetime.timedelta(hours=1)
SHOWN = 15
READS = ("BatchGet", "Describe", "Get", "List", "Lookup", "Search")
UNNAMED = "(AWS's record doesn't say which)"

# What was done, as (after "tried to", in the past, the rest). {role} and the others come from what was asked.
_ROLE = ("change", "changed", "what the role {role} may do")
_LIMIT = ("change", "changed", "the limit on what the role {role} may do")
_RIGHTS = ("change", "changed", "the set of rights {policy}")
_SIGN_IN = ("change", "changed", "a way to sign in from outside AWS")
_ADDRESS = ("change", "changed", "the settings of the sending address {address}")
_ADD_ADDRESS = ("add", "added", "the sending address {address}")
_DROP_ADDRESS = ("remove", "removed", "the sending address {address}")
_REPORTS = ("change", "changed", "where reports about sent mail go")
_SENDING = ("change", "changed", "the settings that mail is sent with")
_RECORDS = ("change", "changed", "what AWS records of what is done")
WORDS = {
    "iam": {
        "UpdateAssumeRolePolicy": ("change", "changed", "who may take on the role {role}"),
        "AttachRolePolicy": _ROLE, "DetachRolePolicy": _ROLE, "PutRolePolicy": _ROLE, "DeleteRolePolicy": _ROLE,
        "PutRolePermissionsBoundary": _LIMIT, "DeleteRolePermissionsBoundary": _LIMIT,
        "CreateRole": ("make", "made", "a new role {role}"), "DeleteRole": ("delete", "deleted", "the role {role}"),
        "CreatePolicy": _RIGHTS, "DeletePolicy": _RIGHTS, "CreatePolicyVersion": _RIGHTS, "DeletePolicyVersion": _RIGHTS,
        "SetDefaultPolicyVersion": _RIGHTS,
        "CreateUser": ("make", "made", "a new user {user}"),
        "CreateAccessKey": ("make", "made", "a new access key, a way to sign in, for the user {user}"),
        "CreateLoginProfile": ("set", "set", "a password to sign in with, for the user {user}"),
        "UpdateLoginProfile": ("set", "set", "a password to sign in with, for the user {user}"),
        "CreateOpenIDConnectProvider": ("add", "added", "a new way to sign in from outside AWS"),
        "CreateSAMLProvider": ("add", "added", "a new way to sign in from outside AWS"),
        "AddClientIDToOpenIDConnectProvider": _SIGN_IN, "UpdateOpenIDConnectProviderThumbprint": _SIGN_IN,
        "UpdateSAMLProvider": _SIGN_IN, "DeleteOpenIDConnectProvider": _SIGN_IN, "DeleteSAMLProvider": _SIGN_IN,
    },
    "ses": {
        "CreateEmailIdentity": _ADD_ADDRESS, "VerifyDomainIdentity": _ADD_ADDRESS, "VerifyEmailIdentity": _ADD_ADDRESS,
        "DeleteEmailIdentity": _DROP_ADDRESS, "DeleteIdentity": _DROP_ADDRESS,
        "PutEmailIdentityDkimAttributes": _ADDRESS, "PutEmailIdentityDkimSigningAttributes": _ADDRESS,
        "PutEmailIdentityFeedbackAttributes": _ADDRESS, "PutEmailIdentityMailFromAttributes": _ADDRESS,
        "PutEmailIdentityConfigurationSetAttributes": _ADDRESS, "CreateEmailIdentityPolicy": _ADDRESS,
        "UpdateEmailIdentityPolicy": _ADDRESS, "DeleteEmailIdentityPolicy": _ADDRESS, "PutIdentityPolicy": _ADDRESS,
        "PutConfigurationSetArchivingOptions": ("change", "changed", "whether COPIES of sent mail are kept"),
        "CreateArchive": ("make", "made", "a place to KEEP COPIES of mail"),
        "CreateConfigurationSetEventDestination": _REPORTS, "UpdateConfigurationSetEventDestination": _REPORTS,
        "DeleteConfigurationSetEventDestination": _REPORTS,
        "CreateConfigurationSet": _SENDING, "DeleteConfigurationSet": _SENDING, "PutConfigurationSetDeliveryOptions": _SENDING,
        "PutConfigurationSetSendingOptions": _SENDING,
    },
    "cloudtrail": {
        "StopLogging": ("STOP", "STOPPED", "AWS's record of what is done"),
        "DeleteTrail": ("DELETE", "DELETED", "a record that AWS keeps of what is done"),
        "CreateTrail": _RECORDS, "UpdateTrail": _RECORDS, "PutEventSelectors": _RECORDS, "PutInsightSelectors": _RECORDS,
    },
    "organizations": {
        "LeaveOrganization": ("take", "TOOK", "{place} OUT of the organization, so none of its rules hold there"),
    },
}


def now():
    return datetime.datetime.now(watch.UTC)


def issuer(identity):
    return (identity.get("sessionContext") or {}).get("sessionIssuer") or {}


def applying(identity, account):
    """A call made with one of the roles that apply, of this account."""
    role = issuer(identity)
    return identity.get("type") == "AssumedRole" and role.get("userName") in APPLIERS.get(account, []) and \
        ACCOUNTS.get(str(role.get("accountId"))) == account  # a role of the same name somewhere else is not this one


def jumpbox(identity):
    """The jumpboxes' role, used on one of the jumpboxes. In the account whose role is taken on, the record of an AssumeRole from
    another account has userIdentity {type: AWSAccount, principalId: "<the role's unique id>:<session name>", accountId}, and the
    session name on an instance is its id. It says readOnly true, and responseElements.credentials has the accessKeyId of the
    session it made."""
    role, _, session = str(identity.get("principalId") or "").partition(":")
    return identity.get("type") == "AWSAccount" and bool(JUMPBOX_ID) and role == JUMPBOX_ID and session in JUMPBOXES


def digest(access_key):
    """What the table holds for a session: enough to know it again, and not the key's id."""
    return hashlib.sha256(str(access_key).encode()).hexdigest() if access_key else None


def why(error):
    """For the log: the kind of error and AWS's code for it. Never its text, which may hold a key, a token or an address."""
    code = str((getattr(error, "response", None) or {}).get("Error", {}).get("Code") or "")
    return f"{type(error).__name__} {code[:60]}".strip()


def by_itself(record, identity):
    """An AWS service acting on its own. invokedBy alone doesn't say that: it is also there when a service acts with a person's
    session, as CloudFormation does."""
    kind = identity.get("type")
    return (kind == "AWSService" or record.get("eventType") == "AwsServiceEvent"
            or ":role/aws-service-role/" in str(issuer(identity).get("arn"))
            or bool(identity.get("invokedBy")) and kind not in ("AssumedRole", "IAMUser", "Root", "AWSAccount", "FederatedUser"))


def role_asked(record):
    asked = record.get("requestParameters") or {}
    arns = [asked.get("roleArn")] + [r.get("ARN") for r in record.get("resources") or [] if r.get("type") == "AWS::IAM::Role"]
    return next((str(arn).rsplit("/", 1)[-1] for arn in arns if arn), None)


def judge(record, account):
    """None if there is nothing to tell. {"session"} for one the jumpbox took, to be noted. Else
    {"apply": it belongs in the apply's one message, "refused", "error"}."""
    source, name = str(record.get("eventSource") or ""), str(record.get("eventName") or "")
    identity = record.get("userIdentity") or {}
    error = str(record.get("errorCode") or "")
    signin = source == "signin.amazonaws.com" or record.get("eventType") == "AwsConsoleSignIn"
    refused = any(word in error for word in watch.REFUSED) or \
        signin and ((record.get("responseElements") or {}).get("ConsoleLogin") == "Failure" or bool(record.get("errorMessage")))
    failed = bool(error) or refused
    leaving = name in ("LeaveOrganization", "CloseAccount")
    reading = str(record.get("readOnly")).lower() == "true" or record.get("readOnly") is None and name.startswith(READS)
    root = identity.get("type") == "Root"
    changes = source in ("iam.amazonaws.com", "cloudtrail.amazonaws.com") or \
        source.startswith(("ses.", "mailmanager.")) and not name.startswith("Send")
    assuming = source == "sts.amazonaws.com" and name.startswith("AssumeRole")
    if not (root or signin or leaving) and by_itself(record, identity):
        return None
    if assuming:  # AWS calls this reading, and it is how one gets to change everything
        role = role_asked(record)
        if role and role not in APPLIERS.get(account, []) and not root:
            return None
        if not role and not failed:
            return None
        if jumpbox(identity) and not refused:
            made = ((record.get("responseElements") or {}).get("credentials") or {}).get("accessKeyId")
            return {"session": digest(made)} if made and not failed else None
    elif not (signin or leaving) and (reading or not (changes or root)):
        return None
    applier = applying(identity, account)
    if failed and not refused and (applier or jumpbox(identity)):
        return None  # it changed nothing, and Terraform tries again
    return {"apply": applier and changes and not failed and not leaving, "refused": refused, "error": failed}


def short(value):
    text = " ".join(str(value or "").split())[:60]
    return f'"{text}"' if text else UNNAMED


def done(record, account):
    """(after "tried to", in the past, the rest)."""
    service = str(record.get("eventSource") or "").split(".")[0]
    name, asked = str(record.get("eventName")), record.get("requestParameters") or {}
    place = f"Family's {account} account"
    if record.get("eventType") == "AwsConsoleSignIn" or service == "signin":
        return "sign in", "signed in", "to AWS's website"
    if service == "sts" and name.startswith("AssumeRole"):
        return "take on", "took on", f"the role {short(role_asked(record))}, which can change everything"
    if name == "CloseAccount":
        return "CLOSE", "CLOSED", place
    words = WORDS.get("ses" if service == "mailmanager" else service, {}).get(name)
    if not words:
        return "make", "made", f'the call "{name}" ({service})'
    named = {"role": asked.get("roleName"), "user": asked.get("userName"),
             "policy": asked.get("policyName") or str(asked.get("policyArn") or "").rsplit("/", 1)[-1],
             "address": asked.get("emailIdentity") or asked.get("identity") or asked.get("domain") or asked.get("emailAddress")}
    return words[0], words[1], words[2].format(place=place, **{key: short(value) for key, value in named.items()})


def actor(identity, account):
    if identity.get("type") == "Root":
        return f"Somebody signed in as the root user of Family's {account} account"
    if issuer(identity).get("userName") in APPLIERS.get(account, []):
        return f'Somebody using the applying role "{issuer(identity)["userName"]}"'
    if identity.get("type") == "AWSAccount":
        role, _, session = str(identity.get("principalId") or "").partition(":")
        if JUMPBOX_ID and role == JUMPBOX_ID:
            return f"Somebody with the jumpbox's role, not on one of the jumpboxes (session {short(session)}),"
        return f"Somebody from another account (session {short(session)})" if session else "Somebody from another account"
    return watch.who(identity)


def single(record, account, found, ssm):
    """(subject, message) for what goes out at once. Never "Expected": an apply's changes go the other way."""
    moment = watch.when(record["eventTime"])
    base, past, rest = done(record, account)
    place = f"Family's {account} account"
    where = "" if place in rest else f" in {place}"
    who = actor(record.get("userIdentity") or {}, account)
    if found["error"]:
        said = f"{who} tried to {base} {rest}{where}, {watch.clock(moment)}, and " + \
            ("AWS refused it." if found["refused"] else "it didn't work.")
    else:
        said = f"{who} {past} {rest}{where}, {watch.clock(moment)}."
    if now() - moment > watch.LATE:
        said = f"THIS MESSAGE IS LATE: it got stuck on the way. {said}"
    try:
        plan, unread = watch.announced(moment, ssm), False
    except Exception:  # noqa: BLE001 - say that, and not that nobody did
        plan, unread = None, True
    thing = f"{'a try' if found['error'] else 'something done'} in {account}"
    if unread:
        subject = f"Family: {thing}. Announced or not: we couldn't check"
        verdict = "We couldn't check whether this was announced. If you don't know why it happened, have it looked into now."
    else:
        subject = f"Family: {thing}. Nobody announced this"
        verdict = "NOBODY ANNOUNCED THIS. If you don't know why it happened, have it looked into now."
        if plan:
            verdict += f" Something else was announced for that time: {plan}"
    technical = f"For whoever looks into it: {record.get('eventName')} ({record.get('eventSource')}), event {record.get('eventID')}."
    return subject, f"{said}\n\n{verdict}\n\n{technical}"


class Once:
    """The announcements' history, read once however many changes an apply made."""

    def __init__(self, make):
        self.make, self.pages = make, None

    def __call__(self):
        return self

    def get_paginator(self, _name):
        return self

    def paginate(self, **asked):
        if self.pages is None:
            self.pages = list(self.make("ssm").get_paginator("get_parameter_history").paginate(**asked))
        return self.pages


def together(account, changes, make, whose="apply"):
    """(subject, message) for what an applying role changed in one account. whose: "apply" for sessions the jumpbox took,
    "other" for sessions it didn't, "unchecked" if that couldn't be looked up. Only the first can be "Expected"."""
    changes = sorted(changes, key=lambda c: c["at"])
    first, last = watch.when(changes[0]["at"]), watch.when(changes[-1]["at"])
    roles = " and ".join(f'"{r}"' for r in sorted({c["role"] for c in changes}))
    span = watch.clock(first)
    if span != watch.clock(last):
        span = f"from {span} to {watch.clock(last)}"
    how_many = "1 change" if len(changes) == 1 else f"{len(changes)} changes"
    where = f"in Family's {account} account, {span}"
    said = {"apply": f"An apply (role {roles}) made {how_many} {where}:",
            "other": f"Somebody used the applying role {roles} in a session that the jumpbox didn't take, and made {how_many} {where}:",
            "unchecked": f"The applying role {roles} made {how_many} {where}, and we couldn't check whether the jumpbox took that "
                         "session:"}[whose]
    if now() - last > watch.LATE + QUIET:
        said = f"THIS MESSAGE IS LATE: it got stuck on the way. {said}"
    lines = {}
    for c in changes:
        lines[c["line"]] = lines.get(c["line"], 0) + 1
    shown = list(lines.items())[:SHOWN]
    listed = "\n".join(f"- {line}" + (f" ({n} times)" if n > 1 else "") for line, n in shown)
    more = len(changes) - sum(n for _, n in shown)
    if more:
        listed += f"\nand {more} more"
    try:
        history = Once(make)
        plans, unread = [watch.announced(watch.when(c["at"]), history) for c in changes], False
    except Exception:  # noqa: BLE001
        plans, unread = [], True
    named = "; ".join(dict.fromkeys(p for p in plans if p))
    if whose == "other":
        subject = f"Family: {account} changed in a session the jumpbox didn't take"
        verdict = "NOBODY ANNOUNCED THIS. If you don't know why it happened, have it looked into now."
        if named:
            verdict += f" Something else was announced for that time: {named}"
    elif whose == "unchecked":
        subject = f"Family: {account} changed. We couldn't check whose session it was"
        verdict = "We couldn't check who did this. If you don't know why it happened, have it looked into now."
        if named:
            verdict += f" This was announced for that time: {named}"
    elif unread:
        subject = f"Family: an apply changed {account}. Announced or not: we couldn't check"
        verdict = "We couldn't check whether this was announced. If you don't know why it happened, have it looked into now."
    elif all(plans):
        subject, verdict = f"Family: an apply changed {account}, as expected", f"Expected: {named}"
    else:
        subject = f"Family: an apply changed {account}. Nobody announced this"
        verdict = "NOBODY ANNOUNCED THIS. If you don't know why it happened, have it looked into now."
        if named:
            verdict += f" Only part of it falls in an announced time: {named}"
    events = ", ".join(c["id"] for c in changes[:3])
    return subject, f"{said}\n{listed}\n\n{verdict}\n\nFor whoever looks into it: the first events are {events}."


# ---------------------------------------------------------------- what was sent, the jumpbox's sessions, and what waits
def item(partition, event):
    return {"pk": {"S": partition}, "sk": {"S": event}}


def sent(make, event):
    return bool(make("dynamodb").get_item(TableName=TABLE, Key=item("sent", event), ConsistentRead=True).get("Item"))


def remember(make, event):
    """Only ever after the send."""
    until = int(now().timestamp()) + 86400
    make("dynamodb").put_item(TableName=TABLE, Item={**item("sent", event), "expires": {"N": str(until)}})


def note_session(make, account, session):
    until = int(now().timestamp()) + 86400
    make("dynamodb").put_item(TableName=TABLE, Item={**item("session", f"{account}#{session}"), "expires": {"N": str(until)}})


def noted(make, account, session):
    if not session:
        return False
    return bool(make("dynamodb").get_item(TableName=TABLE, Key=item("session", f"{account}#{session}"), ConsistentRead=True).get("Item"))


def forget(make, account, event):
    make("dynamodb").delete_item(TableName=TABLE, Key=item(f"apply#{account}", event))


def keep(make, account, change):
    try:  # the same record again must not make the apply look still busy
        make("dynamodb").put_item(TableName=TABLE, Item={**item(f"apply#{account}", change["id"]), "change": {"S": json.dumps(change)}},
                                  ConditionExpression="attribute_not_exists(pk)")
    except Exception as error:  # noqa: BLE001
        if (getattr(error, "response", None) or {}).get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise


def kept(make, account):
    asked = {"TableName": TABLE, "KeyConditionExpression": "pk = :p", "ExpressionAttributeValues": {":p": {"S": f"apply#{account}"}},
             "ConsistentRead": True}
    found = []
    while True:
        page = make("dynamodb").query(**asked)
        found += [json.loads(i["change"]["S"]) for i in page["Items"]]
        if not page.get("LastEvaluatedKey"):
            return found
        asked["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def publish(make, subject, text):
    make("sns").publish(TopicArn=TOPIC, Subject=subject[:100], Message=text)


def handle(record, account, make):
    """One record. Raises if it could be neither sent nor kept."""
    event = str(record.get("eventID") or hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest())
    session = change = out = None
    try:
        found = judge(record, account)
        if not found:
            return
        if "session" in found:
            session = found["session"]
        elif found["apply"]:
            base, past, rest = done(record, account)
            change = {"id": event, "at": watch.when(record["eventTime"]).isoformat(), "arrived": now().isoformat(),
                      "line": f"{past} {rest}", "role": issuer(record["userIdentity"])["userName"],
                      "session": digest(record["userIdentity"].get("accessKeyId"))}
        else:
            out = single(record, account, found, lambda: make("ssm"))
    except Exception as error:  # noqa: BLE001
        print(json.dumps({"undescribed": event, "why": why(error)}))
        out = (f"Family: something in {account} that we can't describe",
               f"Something was done in Family's {account} account, and this check couldn't put it into words. Have it looked into now."
               f"\n\nFor whoever looks into it: event {event}.")
    if session:
        note_session(make, account, session)  # raises, so that it is tried again: without it the apply looks like a stranger's
        return
    try:
        if sent(make, event):
            return
    except Exception as error:  # noqa: BLE001 - better twice than not at all
        print(json.dumps({"unremembered": event, "why": why(error)}))
    if change:
        keep(make, account, change)
        return
    publish(make, *out)
    print(json.dumps({"reported": event}))
    try:
        remember(make, event)
    except Exception as error:  # noqa: BLE001 - it is sent: a second copy later does less harm than failing now
        print(json.dumps({"unremembered": event, "why": why(error)}))


def read(event, make):
    """The new files of the trail that S3 names. One that fails holds up no other; then this raises."""
    failed = 0
    for one in event["Records"]:
        key = None
        try:
            key = urllib.parse.unquote_plus(one["s3"]["object"]["key"])
            account = ACCOUNTS[key.split("/")[3]]  # cloudtrail/AWSLogs/<organization>/<account>/CloudTrail/...
            body = make("s3").get_object(Bucket=one["s3"]["bucket"]["name"], Key=key)["Body"].read()
            records = json.loads(gzip.decompress(body))["Records"]
            for record in records:
                try:
                    handle(record, account, make)
                except Exception as error:  # noqa: BLE001
                    failed += 1
                    print(json.dumps({"unsent": record.get("eventID"), "why": why(error)}))
            make("cloudwatch").put_metric_data(Namespace="Family/Watch", MetricData=[
                {"MetricName": "TrailRead", "Dimensions": [{"Name": "Account", "Value": account}], "Value": 1, "Unit": "Count"}])
        except Exception as error:  # noqa: BLE001
            failed += 1
            print(json.dumps({"unread": key, "why": why(error)}))
    if failed:
        raise RuntimeError(f"{failed} records or files of the trail are not dealt with")


def collect(make):
    """Sends the messages of each account that has gone quiet. A change is let go only after its message has gone, and one
    message's failure holds up no other. No lookup that fails keeps a message back: it goes, and says what couldn't be checked, or
    at worst comes twice. The run is counted only if all of it worked, with what a report needs answering."""
    failed = 0
    for account in sorted(set(ACCOUNTS.values())):
        try:
            changes = []
            for change in kept(make, account):
                try:
                    gone = sent(make, change["id"])
                except Exception as error:  # noqa: BLE001 - better twice than never
                    print(json.dumps({"unremembered": change["id"], "why": why(error)}))
                    gone = False
                if not gone:
                    changes.append(change)
                    continue
                try:
                    forget(make, account, change["id"])
                except Exception as error:  # noqa: BLE001 - its message has gone; it must not hold the others back
                    failed += 1
                    print(json.dumps({"unforgotten": change["id"], "why": why(error)}))
            if not changes:
                continue
            arrived = [watch.when(c["arrived"]) for c in changes]
            if now() - max(arrived) < QUIET and now() - min(arrived) < LONGEST_WAIT:
                continue
            groups = {}
            for change in changes:
                try:
                    whose = "apply" if noted(make, account, change.get("session")) else "other"
                except Exception as error:  # noqa: BLE001
                    print(json.dumps({"unchecked": change["id"], "why": why(error)}))
                    whose = "unchecked"
                groups.setdefault(whose, []).append(change)
        except Exception as error:  # noqa: BLE001
            failed += 1
            print(json.dumps({"unsent apply": account, "why": why(error)}))
            continue
        for whose, group in sorted(groups.items()):
            try:
                publish(make, *together(account, group, make, whose))
                print(json.dumps({"reported apply": account, "whose": whose, "changes": len(group)}))
                for change in group:
                    try:
                        remember(make, change["id"])
                    except Exception as error:  # noqa: BLE001
                        print(json.dumps({"unremembered": change["id"], "why": why(error)}))
                    forget(make, account, change["id"])
            except Exception as error:  # noqa: BLE001
                failed += 1
                print(json.dumps({"unsent apply": account, "why": why(error)}))
    make("sns").get_topic_attributes(TopicArn=TOPIC)
    make("ssm").get_parameter_history(Name=watch.ANNOUNCED, MaxResults=1)
    if failed:
        raise RuntimeError(f"{failed} applies still can't be reported")
    make("cloudwatch").put_metric_data(Namespace="Family/Watch", MetricData=[{"MetricName": "Collected", "Value": 1, "Unit": "Count"}])


# ---------------------------------------------------------------- once a day: are copies of mail being kept
def pages(call, key, **asked):
    found = []
    while True:
        page = call(**asked)
        found += page.get(key) or []
        if not page.get("NextToken"):
            return found
        asked["NextToken"] = page["NextToken"]


def copies(account, make):
    """What keeps copies of mail in this account now, in words. Raises if it can't be seen."""
    keys = make("sts").assume_role(RoleArn=READERS[account], RoleSessionName="family-watch")["Credentials"]
    keys = {"aws_access_key_id": keys["AccessKeyId"], "aws_secret_access_key": keys["SecretAccessKey"],
            "aws_session_token": keys["SessionToken"]}
    ses, manager = make("sesv2", MAIL_REGION, **keys), make("mailmanager", MAIL_REGION, **keys)
    if "ArchivingOptions" not in ses.meta.service_model.operation_model("GetConfigurationSet").output_shape.members:
        raise RuntimeError("this boto3 is too old to see whether a configuration set keeps copies")
    found = []
    for name in pages(ses.list_configuration_sets, "ConfigurationSets"):
        if (ses.get_configuration_set(ConfigurationSetName=name).get("ArchivingOptions") or {}).get("ArchiveArn"):
            found.append(f"the mail settings {short(name)} keep a copy of every message sent with them")
    for archive in pages(manager.list_archives, "Archives"):
        going = ", which is being deleted and still holds what it kept" if archive.get("ArchiveState") == "PENDING_DELETION" else ""
        found.append(f"there is a store of mail copies called {short(archive.get('ArchiveName'))}{going}")
    return found


def mail(make):
    """Says what it finds every time it looks, and says so if it can't look."""
    failed = 0
    for account in sorted(READERS):
        try:
            found = copies(account, make)
            print(json.dumps({"looked for copies of mail": account, "found": len(found)}))
            if not found:
                continue
            listed = "\n".join(f"- {line}" for line in found[:SHOWN])
            subject = f"Family: copies of mail are being KEPT in {account}"
            text = (f"On {watch.clock(now())}, Family's {account} account was keeping copies of mail. A sign-in code can be read in one:"
                    f"\n{listed}\n\nNothing should do this. Have it looked into now. This comes every day until it is gone.")
        except Exception as error:  # noqa: BLE001
            print(json.dumps({"unseen": account, "why": why(error)}))
            subject = f"Family: we couldn't check {account} for copies of mail"
            text = (f"On {watch.clock(now())}, this check couldn't look into Family's {account} account to see whether copies of mail "
                    "are kept. Have it looked into.")
        try:
            publish(make, subject, text)
        except Exception as error:  # noqa: BLE001
            failed += 1
            print(json.dumps({"unsent": account, "why": why(error)}))
    if failed:
        raise RuntimeError(f"{failed} findings about mail are not sent")


def dispatch(event, make):
    if "Records" in event:
        read(event, make)
    elif event.get("mail"):
        mail(make)
    elif event.get("Event") != "s3:TestEvent":  # what S3 sends when the notification is made
        raise ValueError("an event this function doesn't know")


def handler(event, _context=None, make=watch.client):
    """The two scheduled runs that try again by themselves raise nothing: a failed event goes to the queue, and theirs don't
    belong there."""
    if event.get("collect") or event.get("retry"):
        try:
            if event.get("collect"):
                collect(make)
            else:
                watch.drain([(None, FAILED)], lambda waiting: dispatch(waiting, make), make)
        except Exception as error:  # noqa: BLE001
            print(json.dumps({"failed": sorted(event), "why": why(error)}))
            return "failed"
        return "done"
    dispatch(event, make)
    return "done"
