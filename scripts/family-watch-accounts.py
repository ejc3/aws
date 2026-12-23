"""family-watch-accounts: tells the owner, in one plain sentence, what is done inside Family's production and backup accounts.

family-watch watches the organization's rules from outside. This reads what AWS records inside the two accounts
(family-watch-accounts.tf), from the organization's trail, each file as it arrives, and reports:

  1. any change in IAM: the roles, what they may do, and the ways to sign in, those that IAM Identity Center makes for
     somebody in the main account included;
  2. anybody taking on one of the roles that apply, unless it is the jumpbox's role on one of the jumpboxes; anybody taking on
     a role that Identity Center gives a person; and any taking of the root user's powers from the main account (AssumeRoot);
  3. anything the account's root user does, any sign-in to AWS's website, and leaving the organization or closing the account;
  4. any change to the mail service (never a send);
  5. any change to CloudTrail, which is what writes these records.
Refused tries at these are reported too. A refused try from the main account at an applying role is not in the two accounts'
records: AWS records it in the main account, and part one's bus brings it here. A try from an account outside the organization
can't be seen.

A caller's first refused or failed try at each thing goes at once, up to five in a clock hour. The rest are counted, and one
message after that hour says how many, and at what.

One copy of the function runs at a time (family-watch-accounts.tf), so what it reads from its table and writes back is its own. Reading is never reported, nor what an AWS service does by itself (except 3). A service
that acts with a person's session (CloudFormation, say) is that person acting, and is reported.

The changes (1, 4, 5) that an applying role made are kept in a table and go out as ONE message for each account, once nothing new
has come for 15 minutes (or after an hour, so that a steady trickle can't hold it back). It says "Expected" only if every change
falls in a time that scripts/family-announce.sh named. Everything else goes at once, a message each, and is never "Expected".

An applying role's name doesn't say who used it. So each time one of them is taken, the session is noted (a digest of its
access key's id, for a day) with who took it. Changes in a session that the jumpbox took are an apply's. Changes in one that
somebody else took, and changes in one that no record was read of, each go in a message of their own, never "Expected". Records
arrive in any order, so this is decided when the message is sent.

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
import re
import time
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
EAST = os.environ.get("EAST_QUEUE", "")  # where an event waits that us-east-1 couldn't forward
QUIET = datetime.timedelta(minutes=15)
LONGEST_WAIT = datetime.timedelta(hours=1)
SHOWN = 15
TOLD_AT_ONCE = 5  # a caller's refused or failed tries that get a message of their own in one hour
TARGETS_KEPT = 200
SENDING = {}  # what this copy of the function has begun to send, and when: for while the table can't be written
CAN_CHANGE_ALL = "which can change everything"
SSO_ROLE = "AWSReservedSSO_"  # a role that IAM Identity Center makes for people it lets in
SSO_ITSELF = ":role/aws-service-role/sso.amazonaws.com/"
REPORTS_ALLOWED = {"BOUNCE", "COMPLAINT"}  # what a report about sent mail may be about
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
SIGN_INS = {
    "ConsoleLogin": ("sign in", "signed in", "to AWS's website"),
    "CheckMfa": ("enter", "entered", "a second sign-in code"),
    "GetSigninToken": ("get", "got", "a way into AWS's website without a password"),
    "SwitchRole": ("switch", "switched", "to another role on AWS's website"),
    "PasswordRecoveryRequested": ("ask", "asked", "to reset the root password"),
    "PasswordRecoveryCompleted": ("reset", "reset", "the root password"),
    "PasswordUpdated": ("change", "changed", "a password to sign in with"),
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


def by_itself(record, identity):
    """An AWS service acting on its own. invokedBy alone doesn't say that: it is also there when a service acts with a person's
    session, as CloudFormation does."""
    kind = identity.get("type")
    return (kind == "AWSService" or record.get("eventType") == "AwsServiceEvent"
            or ":role/aws-service-role/" in str(issuer(identity).get("arn"))
            or bool(identity.get("invokedBy")) and kind not in ("AssumedRole", "IAMUser", "Root", "AWSAccount", "FederatedUser"))


def identity_center(identity):
    """IAM Identity Center's own role: it changes IAM here when somebody in the main account gives a person a way in."""
    return SSO_ITSELF in str(issuer(identity).get("arn"))


def refused_resource(record):
    """What AWS says was refused: many such records say nothing of what was asked."""
    found = re.search(r"on resource: (arn:[\w:/+=,.@-]+)", str(record.get("errorMessage") or ""))
    return found[1].rstrip(".:") if found else None


def role_asked(record):
    asked = record.get("requestParameters") or {}
    arns = [asked.get("roleArn")] + [r.get("ARN") for r in record.get("resources") or [] if r.get("type") == "AWS::IAM::Role"]
    arns.append(refused_resource(record))
    return next((str(arn).rsplit("/", 1)[-1] for arn in arns if arn and ":role/" in str(arn)), None)


def signed_in(record):
    return record.get("eventSource") == "signin.amazonaws.com" or record.get("eventType") == "AwsConsoleSignIn"


def from_jumpbox_main(identity):
    """The same, as the main account's own record names it."""
    return issuer(identity).get("userName") in watch.PEOPLE and str(identity.get("principalId") or "").partition(":")[2] in JUMPBOXES


def judge(record, account):
    """None if there is nothing to tell or note. Else what there is of: "note", (session, who took it) of an applying role;
    "tell", True with "apply" (it belongs in the apply's one message), "refused" and "error"."""
    source, name = str(record.get("eventSource") or ""), str(record.get("eventName") or "")
    identity = record.get("userIdentity") or {}
    error = str(record.get("errorCode") or "")
    signin = signed_in(record)
    response = record.get("responseElements") or {}
    refused = any(word in error for word in watch.REFUSED) or \
        signin and (response.get(name) == "Failure" or bool(record.get("errorMessage")))
    failed = bool(error) or refused
    leaving = name in ("LeaveOrganization", "CloseAccount")
    reading = str(record.get("readOnly")).lower() == "true" or record.get("readOnly") is None and name.startswith(READS)
    root = identity.get("type") == "Root"
    changes = source in ("iam.amazonaws.com", "cloudtrail.amazonaws.com") or \
        source.startswith(("ses.", "mailmanager.")) and not name.startswith("Send")
    powers = source == "sts.amazonaws.com" and name == "AssumeRoot"
    assuming = source == "sts.amazonaws.com" and name.startswith("AssumeRole")
    centre = source == "iam.amazonaws.com" and identity_center(identity) and not reading
    found = {"tell": True, "apply": False, "refused": refused, "error": failed}
    if powers:  # always: it is the root user's powers, however it went
        return found
    if assuming:  # AWS calls this reading, and it is how one gets to change everything
        role = role_asked(record)
        applies = role in APPLIERS.get(account, [])
        note = None
        made = (response.get("credentials") or {}).get("accessKeyId")
        ours = jumpbox(identity)
        if applies and made and not failed:  # noted whoever took it, so that "not the jumpbox" and "not seen" stay apart
            note = (digest(made), "jumpbox" if ours else "other")
        quiet = {"note": note} if note else None
        matters = applies or role is not None and role.startswith(SSO_ROLE)
        if role and not matters and not root or not role and not failed:
            return quiet
        if by_itself(record, identity) and not root or ours and not refused:
            return quiet
        if failed and not refused and (ours or from_jumpbox_main(identity)):
            return None
        return {**found, **(quiet or {})}
    if not (root or signin or leaving or centre) and by_itself(record, identity):
        return None
    if not (signin or leaving) and (reading or not (changes or root)):
        return None
    applier = applying(identity, account)
    if failed and not refused and not leaving and (applier or jumpbox(identity)):
        return None  # it changed nothing, and Terraform tries again
    found["apply"] = applier and changes and not failed and not leaving
    return found


def short(value):
    text = " ".join(str(value or "").split())[:60]
    return f'"{text}"' if text else UNNAMED


def done(record, account):
    """(after "tried to", in the past, the rest)."""
    service = str(record.get("eventSource") or "").split(".")[0]
    name, asked = str(record.get("eventName")), record.get("requestParameters") or {}
    place = f"Family's {account} account"
    if signed_in(record):
        return SIGN_INS.get(name) or ("make", "made", f'the call "{name}" (signing in)')
    if service == "sts" and name == "AssumeRoot":
        return "take on", "took on", f"the root user's powers in {place}"
    if service == "sts" and name.startswith("AssumeRole"):
        role = role_asked(record)
        if role in APPLIERS.get(account, []):
            what = f", {CAN_CHANGE_ALL}"
        else:
            what = ", a way in that IAM Identity Center gives a person" if str(role).startswith(SSO_ROLE) else ""
        return "take on", "took on", f"the role {short(role)}{what}"
    if name == "CloseAccount":
        return "CLOSE", "CLOSED", place
    words = WORDS.get("ses" if service == "mailmanager" else service, {}).get(name)
    if not words:
        return "make", "made", f'the call "{name}" ({service})'
    named = {"role": asked.get("roleName"), "user": asked.get("userName"),
             "policy": asked.get("policyName") or str(asked.get("policyArn") or "").rsplit("/", 1)[-1],
             "address": asked.get("emailIdentity") or asked.get("identity") or asked.get("domain") or asked.get("emailAddress")}
    return words[0], words[1], words[2].format(place=place, **{key: short(value) for key, value in named.items()})


def actor(record, account):
    identity = record.get("userIdentity") or {}
    if identity.get("type") != "AWSAccount" and identity.get("accountId") and identity["accountId"] not in ACCOUNTS \
            and str(record.get("recipientAccountId")) not in ACCOUNTS and record.get("recipientAccountId"):
        return f"{watch.who(identity)} (in the main account)"
    if identity.get("type") == "Root":
        if signed_in(record) and (record.get("errorMessage") or (record.get("responseElements") or {}).get(record.get("eventName")) == "Failure"):
            return "Somebody"  # nobody is signed in
        return f"Somebody signed in as the root user of Family's {account} account"
    if identity_center(identity):
        return "Somebody in the main account, through IAM Identity Center (which decides who can get in),"
    if identity.get("type") == "SAMLUser":
        return "Somebody signing in through IAM Identity Center"
    if applying(identity, account):
        return f'Somebody using the applying role "{issuer(identity)["userName"]}"'
    if jumpbox(identity):
        return "The owner's jumpbox"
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
    who = actor(record, account)
    if found["error"] and signed_in(record) and (record.get("userIdentity") or {}).get("type") == "Root":
        rest += " as the root user"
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


def history(make):
    """The run's one reading of the announcements."""
    return getattr(make, "history", None) or Once(make)


def together(account, changes, make, whose="apply"):
    """(subject, message) for what an applying role changed in one account. whose: "apply" for sessions the jumpbox took,
    "other" for sessions that somebody else was seen to take, "unknown" if no record of the taking was read or it couldn't be
    looked up. Only the first can be "Expected"."""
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
            "unknown": f"The applying role {roles} made {how_many} {where}, and we couldn't check whose session it was:"}[whose]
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
        said_before = history(make)
        plans, unread = [watch.announced(watch.when(c["at"]), said_before) for c in changes], False
    except Exception:  # noqa: BLE001
        plans, unread = [], True
    named = "; ".join(dict.fromkeys(p for p in plans if p))
    if whose == "other":
        subject = f"Family: {account} changed in a session the jumpbox didn't take"
        verdict = "NOBODY ANNOUNCED THIS. If you don't know why it happened, have it looked into now."
        if named:
            verdict += f" Something else was announced for that time: {named}"
    elif whose == "unknown":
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


# ---------------------------------------------------------------- what was sent, the sessions, and what waits
def item(partition, event):
    return {"pk": {"S": partition}, "sk": {"S": event}}


def in_batches(call, request, left, answer):
    """One batched call to the table, again for what it left out. Raises if something is still left."""
    for attempt in range(6):
        out = call(RequestItems=request)
        answer(out)
        request = out.get(left)
        if not request:
            return
        time.sleep(0.05 * 2 ** attempt)
    raise RuntimeError("the table left part of a batch undone")


def look_up(make, keys):
    """{(partition, name): item} for those of these keys that the table has."""
    keys, found = list(dict.fromkeys(keys)), {}

    def answer(out):
        for one in out["Responses"].get(TABLE, []):
            found[(one["pk"]["S"], one["sk"]["S"])] = one

    for start in range(0, len(keys), 100):
        asked = {TABLE: {"Keys": [item(*key) for key in keys[start:start + 100]], "ConsistentRead": True}}
        in_batches(make("dynamodb").batch_get_item, asked, "UnprocessedKeys", answer)
    return found


def write(make, puts=(), deletes=()):
    requests = [{"PutRequest": {"Item": one}} for one in puts] + [{"DeleteRequest": {"Key": item(*key)}} for key in deletes]
    for start in range(0, len(requests), 25):
        in_batches(make("dynamodb").batch_write_item, {TABLE: requests[start:start + 25]}, "UnprocessedItems", lambda _out: None)


def marker(event):
    """That this event was sent, or counted. Only ever written after that."""
    return {**item("sent", event), "expires": {"N": str(int(now().timestamp()) + 86400)}}


def remember(make, event):
    make("dynamodb").put_item(TableName=TABLE, Item=marker(event))


def query(make, partition):
    asked = {"TableName": TABLE, "KeyConditionExpression": "pk = :p", "ExpressionAttributeValues": {":p": {"S": partition}},
             "ConsistentRead": True}
    found = []
    while True:
        page = make("dynamodb").query(**asked)
        found += page["Items"]
        if not page.get("LastEvaluatedKey"):
            return found
        asked["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def publish(make, subject, text):
    make("sns").publish(TopicArn=TOPIC, Subject=subject[:100], Message=text)


def caller(identity):
    """Who to count the tries of. A role is one caller whatever it calls its sessions."""
    return str(issuer(identity).get("arn") or (str(identity.get("principalId") or "").partition(":")[0] if identity.get("type") == "AWSAccount"
               else identity.get("arn") or identity.get("principalId") or identity.get("type")))


def target(record):
    """What a try was at, by name."""
    asked = record.get("requestParameters")
    asked = asked if isinstance(asked, dict) else {}
    keys = ("roleName", "userName", "policyArn", "policyName", "emailIdentity", "identity", "domain", "emailAddress",
            "configurationSetName", "name", "trailName", "archiveName", "archiveId", "roleArn", "targetPrincipal")
    named = next((asked[key] for key in keys if asked.get(key)), None) or refused_resource(record)
    return short(str(named).rsplit("/", 1)[-1]) if named else "(not named)"


def entry(record, account):
    """What to do about one record, without asking AWS anything: None, or its id with "note", and "change" (for an apply's
    message) or "found" (a message of its own, not yet put into words). What can't be judged is one that says so."""
    event = str(record.get("eventID") or hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest())
    try:
        found = judge(record, account)
        if not found:
            return None
        made = {"id": event, "note": found.get("note")}
        if not found.get("tell"):
            return made
        if found["apply"]:
            _, past, rest = done(record, account)
            made["change"] = {"id": event, "at": watch.when(record["eventTime"]).isoformat(), "arrived": now().isoformat(),
                              "line": f"{past} {rest}", "role": issuer(record["userIdentity"])["userName"],
                              "session": digest(record["userIdentity"].get("accessKeyId"))}
            return made
        identity = record.get("userIdentity") or {}
        if record.get("eventName") == "AssumeRoot" and identity.get("principalId"):
            # The main account's record and the target's are one taking: once is enough.
            made["id"] = f"root:{account}:{identity['principalId']}:{str(record.get('eventTime'))[:16]}:{found['error']}"
        return {**made, "record": record, "found": found}
    except Exception as error:  # noqa: BLE001
        print(json.dumps({"undescribed": event, "why": watch.why(error)}))
        return {"id": event, "note": None, "record": record, "found": None}


def words(one, account, make):
    """(subject, message) for one that goes out by itself."""
    try:
        return single(one["record"], account, one["found"], history(make))
    except Exception as error:  # noqa: BLE001
        print(json.dumps({"undescribed": one["id"], "why": watch.why(error)}))
        return (f"Family: something in {account} that we can't describe",
                f"Something was done in Family's {account} account, and this check couldn't put it into words. Have it looked into now."
                f"\n\nFor whoever looks into it: event {one['id']}.")


def handle_all(records, account, make):
    """All the records of one file for one account: what isn't a refused or failed try first, so that a flood of those holds
    nothing up. Returns how many could be neither sent, counted nor kept."""
    entries = {}
    for record in records:
        made = entry(record, account)
        if made:
            entries.setdefault(made["id"], made)
    failed = 0
    noting = [{**item("session", f"{account}#{e['note'][0]}"), "by": {"S": e["note"][1]},
               "expires": {"N": str(int(now().timestamp()) + 86400)}} for e in entries.values() if e.get("note")]
    try:
        write(make, noting)  # before anything is marked sent: a note that is lost makes an apply look unknown
    except Exception as error:  # noqa: BLE001
        print(json.dumps({"unnoted": len(noting), "why": watch.why(error)}))
        failed += len(noting)
    telling = [e for e in entries.values() if "found" in e or e.get("change")]
    try:
        gone = look_up(make, [("sent", e["id"]) for e in telling])
    except Exception as error:  # noqa: BLE001 - better twice than not at all
        print(json.dumps({"unremembered": len(telling), "why": watch.why(error)}))
        gone = {}
    telling = [e for e in telling if ("sent", e["id"]) not in gone]

    tries = {}
    for one in telling:
        if one.get("change"):
            continue
        if one["found"] and one["found"]["error"]:
            tries.setdefault(caller(one["record"].get("userIdentity") or {}), []).append(one)
            continue
        try:
            send_one(make, one["id"], words(one, account, make))
        except Exception as error:  # noqa: BLE001
            failed += 1
            print(json.dumps({"unsent": one["id"], "why": watch.why(error)}))

    changes = [e["change"] for e in telling if e.get("change")]
    if changes:
        try:
            partition = f"apply#{account}"
            there = look_up(make, [(partition, c["id"]) for c in changes])  # the same again must not make the apply look busy
            write(make, [{**item(partition, c["id"]), "change": {"S": json.dumps(c)}} for c in changes if (partition, c["id"]) not in there])
        except Exception as error:  # noqa: BLE001
            failed += len(changes)
            print(json.dumps({"unkept": len(changes), "why": watch.why(error)}))

    for who, group in tries.items():
        try:
            failed += count(make, account, who, group)
        except Exception as error:  # noqa: BLE001
            failed += len(group)
            print(json.dumps({"unsent": group[0]["id"], "why": watch.why(error)}))
    return failed


def send_one(make, event, message):
    publish(make, *message)
    print(json.dumps({"reported": event}))
    try:
        remember(make, event)
    except Exception as error:  # noqa: BLE001 - it is sent: a second copy later does less harm than failing now
        print(json.dumps({"unremembered": event, "why": watch.why(error)}))


def count(make, account, who, group):
    """One caller's refused or failed tries. The first at each new thing is sent, up to TOLD_AT_ONCE in a clock hour; the rest
    are counted, for one message after that hour. Returns how many could be neither sent nor counted."""
    name = f"{account}#{int(now().timestamp()) // 3600}#{hashlib.sha256(who.encode()).hexdigest()[:32]}"
    kept_row = make("dynamodb").get_item(TableName=TABLE, Key=item("tries", name), ConsistentRead=True).get("Item")
    row = {"who": None, "told": [], "more": 0, "targets": [], "first": None, **json.loads((kept_row or {}).get("row", {}).get("S", "{}"))}
    counted, failures, left = [], 0, 0
    for n, one in enumerate(group):
        record = one["record"]
        at = target(record)
        call = f"{record.get('eventSource')} {record.get('eventName')} {at}"
        if call not in row["told"] and len(row["told"]) < TOLD_AT_ONCE:
            try:
                send_one(make, one["id"], words(one, account, make))
                row["told"].append(call)
            except Exception as error:  # noqa: BLE001
                failures += 1
                print(json.dumps({"unsent": one["id"], "why": watch.why(error)}))
                if failures == 3:  # it isn't going: leave the rest for the next try
                    left = len(group) - n - 1
                    break
            continue
        counted.append(one["id"])
        row["more"] += 1
        if at not in row["targets"] and len(row["targets"]) < TARGETS_KEPT:
            row["targets"].append(at)
        if not row["first"]:
            base, _, rest = done(record, account)
            row["who"], row["first"] = actor(record, account), f"{base} {rest}"
    make("dynamodb").put_item(TableName=TABLE, Item={**item("tries", name), "row": {"S": json.dumps(row)},
                                                     "expires": {"N": str(int(now().timestamp()) + 14 * 86400)}})
    try:
        write(make, [marker(event) for event in counted])
    except Exception as error:  # noqa: BLE001 - counted: again would only count it twice
        print(json.dumps({"unremembered": len(counted), "why": watch.why(error)}))
    return failures + left


def handle(record, account, make):
    """One record. Raises if it could be neither sent, counted nor kept."""
    if handle_all([record], account, make):
        raise RuntimeError("a record is not dealt with")


def read(event, make):
    """The new files of the trail that S3 names. One that fails holds up no other; then this raises."""
    failed = 0
    for one in event["Records"]:
        key = None
        try:
            key = urllib.parse.unquote_plus(one["s3"]["object"]["key"])
            account = ACCOUNTS[key.split("/")[3]]  # cloudtrail/AWSLogs/<organization>/<account>/CloudTrail/...
            body = make("s3").get_object(Bucket=one["s3"]["bucket"]["name"], Key=key)["Body"].read()
            failed += handle_all(json.loads(gzip.decompress(body))["Records"], account, make)
            make("cloudwatch").put_metric_data(Namespace="Family/Watch", MetricData=[
                {"MetricName": "TrailRead", "Dimensions": [{"Name": "Account", "Value": account}], "Value": 1, "Unit": "Count"}])
        except Exception as error:  # noqa: BLE001
            failed += 1
            print(json.dumps({"unread": key, "why": watch.why(error)}))
    if failed:
        raise RuntimeError(f"{failed} records or files of the trail are not dealt with")


def from_main(event, make):
    """A try in the main account at an applying role or at root's powers there, which AWS refused: part one's bus brings it."""
    record = event.get("detail") or {}
    asked = record.get("requestParameters") or {}
    named = " ".join(str(x) for x in (asked.get("roleArn"), asked.get("targetPrincipal"), refused_resource(record)) if x)
    account = next((name for number, name in ACCOUNTS.items() if number in named), None)
    if account:
        handle(record, account, make)


def begun(make, names):
    """Those of these that a send was begun for within the last hour: by the table's mark, or by this copy's own."""
    try:
        marks = look_up(make, [("sending", name) for name in names])
    except Exception as error:  # noqa: BLE001
        print(json.dumps({"unremembered": len(names), "why": watch.why(error)}))
        marks = {}
    since = now().timestamp() - 3600
    return {name for name in names
            if max(SENDING.get(name, 0), int(marks.get(("sending", name), {}).get("at", {}).get("N", 0))) > since}


def begin(make, names):
    """Before a send: so that one the table then can't be told of is not sent again every few minutes."""
    at = int(now().timestamp())
    SENDING.update(dict.fromkeys(names, at))
    try:
        write(make, [{**item("sending", name), "at": {"N": str(at)}, "expires": {"N": str(at + 86400)}} for name in names])
    except Exception as error:  # noqa: BLE001 - send all the same
        print(json.dumps({"unmarked": len(names), "why": watch.why(error)}))


def give_up(make, names):
    """The send failed: it is tried again."""
    for name in names:
        SENDING.pop(name, None)
    try:
        write(make, deletes=[("sending", name) for name in names])
    except Exception as error:  # noqa: BLE001
        print(json.dumps({"unmarked": len(names), "why": watch.why(error)}))


def send_counts(make):
    """One message for what was only counted in an hour that is over. Returns how many couldn't be sent."""
    failed, hour = 0, int(now().timestamp()) // 3600
    for one in query(make, "tries"):
        try:
            account, counted, _ = name = one["sk"]["S"].split("#")
            if int(counted) >= hour:
                continue
            row = json.loads(one.get("row", {}).get("S", "{}"))
            more, name = row.get("more", 0), one["sk"]["S"]
            if more:
                if begun(make, [name]):
                    continue  # the row stays: that send may never have left
                start = datetime.datetime.fromtimestamp(int(counted) * 3600, watch.UTC)
                targets = row.get("targets") or []
                named = ", ".join(targets[:5]) + (f" and {len(targets) - 5} others" if len(targets) > 5 else "")
                times = "1 more time" if more == 1 else f"{more} more times"
                things = "1 thing" if len(targets) == 1 else f"{len(targets)} things"
                begin(make, [name])
                try:
                    publish(make, f"Family: more refused or failed tries in {account}. Nobody announced this",
                            f"{row.get('who') or 'Somebody we cannot name'} tried {times} in Family's {account} account, in the hour "
                            f"from {watch.clock(start)}, at {things}: {named or 'not named'}. The first of these was to "
                            f"{row.get('first') or 'do something that was not written down'}. AWS refused each, or it didn't work."
                            "\n\nNOBODY ANNOUNCED THIS. If you don't know why it happens, have it looked into now.")
                except Exception:
                    give_up(make, [name])
                    raise
            write(make, deletes=[("tries", one["sk"]["S"])])
        except Exception as error:  # noqa: BLE001
            failed += 1
            print(json.dumps({"unsent count": one["sk"]["S"], "why": watch.why(error)}))
    return failed


def send_applies(make, account):
    """The messages of one account that has gone quiet. A change is let go only after its message has gone. No lookup that fails
    keeps a message back: it goes, and says what couldn't be checked, or at worst comes twice. Returns how many failed."""
    partition, failed = f"apply#{account}", 0
    changes = [json.loads(one["change"]["S"]) for one in query(make, partition)]
    if not changes:
        return 0
    try:
        gone = look_up(make, [("sent", c["id"]) for c in changes])
    except Exception as error:  # noqa: BLE001 - better twice than never
        print(json.dumps({"unremembered": account, "why": watch.why(error)}))
        gone = {}
    over = [(partition, c["id"]) for c in changes if ("sent", c["id"]) in gone]
    try:
        write(make, deletes=over)
    except Exception as error:  # noqa: BLE001 - their message has gone; they must not hold the others back
        failed += 1
        print(json.dumps({"unforgotten": account, "why": watch.why(error)}))
    changes = [c for c in changes if ("sent", c["id"]) not in gone]
    if changes:
        going = begun(make, [c["id"] for c in changes])
        changes = [c for c in changes if c["id"] not in going]
    if not changes:
        return failed
    arrived = [watch.when(c["arrived"]) for c in changes]
    if now() - max(arrived) < QUIET and now() - min(arrived) < LONGEST_WAIT:
        return failed
    try:
        notes = look_up(make, [("session", f"{account}#{c['session']}") for c in changes if c.get("session")])
    except Exception as error:  # noqa: BLE001
        print(json.dumps({"unchecked": account, "why": watch.why(error)}))
        notes = {}
    groups = {}
    for change in changes:
        by = notes.get(("session", f"{account}#{change.get('session')}"), {}).get("by", {}).get("S")
        groups.setdefault({"jumpbox": "apply", "other": "other"}.get(by, "unknown"), []).append(change)
    for whose, group in sorted(groups.items()):
        try:
            message = together(account, group, make, whose)
            begin(make, [c["id"] for c in group])
            try:
                publish(make, *message)
            except Exception:
                give_up(make, [c["id"] for c in group])
                raise
            print(json.dumps({"reported apply": account, "whose": whose, "changes": len(group)}))
            try:
                write(make, [marker(c["id"]) for c in group])
            except Exception as error:  # noqa: BLE001
                print(json.dumps({"unremembered": account, "why": watch.why(error)}))
            write(make, deletes=[(partition, c["id"]) for c in group])
        except Exception as error:  # noqa: BLE001
            failed += 1
            print(json.dumps({"unsent apply": account, "why": watch.why(error)}))
    return failed


def collect(make):
    """Sends what has waited long enough. One account's or message's failure holds up no other. The run is counted only if all
    of it worked, with what a report needs answering."""
    failed = 0
    for account in sorted(set(ACCOUNTS.values())):
        try:
            failed += send_applies(make, account)
        except Exception as error:  # noqa: BLE001
            failed += 1
            print(json.dumps({"unsent apply": account, "why": watch.why(error)}))
    failed += send_counts(make)
    make("sns").get_topic_attributes(TopicArn=TOPIC)
    make("ssm").get_parameter_history(Name=watch.ANNOUNCED, MaxResults=1)
    if failed:
        raise RuntimeError(f"{failed} messages still can't be sent")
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
    """What keeps mail in this account now, or passes it or what it says on, in words. Raises if it can't be seen."""
    keys = make("sts").assume_role(RoleArn=READERS[account], RoleSessionName="family-watch")["Credentials"]
    keys = {"aws_access_key_id": keys["AccessKeyId"], "aws_secret_access_key": keys["SecretAccessKey"],
            "aws_session_token": keys["SessionToken"]}
    ses, manager = make("sesv2", MAIL_REGION, **keys), make("mailmanager", MAIL_REGION, **keys)
    if "ArchivingOptions" not in ses.meta.service_model.operation_model("GetConfigurationSet").output_shape.members:
        raise RuntimeError("this boto3 is too old to see whether a configuration set keeps copies")
    receiving = make("ses", MAIL_REGION, **keys)
    found = []
    for name in pages(ses.list_configuration_sets, "ConfigurationSets"):
        if (ses.get_configuration_set(ConfigurationSetName=name).get("ArchivingOptions") or {}).get("ArchiveArn"):
            found.append(f"the mail settings {short(name)} keep a copy of every message sent with them")
        for report in ses.get_configuration_set_event_destinations(ConfigurationSetName=name).get("EventDestinations") or []:
            if report.get("Enabled") and set(report.get("MatchingEventTypes") or []) - REPORTS_ALLOWED:
                found.append(f"the mail settings {short(name)} send reports about more than bounces and complaints to "
                             f"{short(report.get('Name'))}, with each message's subject and, for clicks, its links")
    active = (receiving.describe_active_receipt_rule_set().get("Metadata") or {}).get("Name")
    for rules in pages(receiving.list_receipt_rule_sets, "RuleSets"):
        working = ", which is the one at work" if rules.get("Name") == active else ""
        found.append(f"there are rules for mail that comes in, called {short(rules.get('Name'))}{working}")
    for call, key, label, what in ((manager.list_rule_sets, "RuleSets", "RuleSetName", "a set of rules that acts on mail"),
                                   (manager.list_relays, "Relays", "RelayName", "a relay that passes mail to another server"),
                                   (manager.list_ingress_points, "IngressPoints", "IngressPointName", "a way for mail to come in")):
        found += [f"there is {what}, called {short(one.get(label))}" for one in pages(call, key)]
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
            more = f"\nand {len(found) - SHOWN} more" if len(found) > SHOWN else ""
            subject = f"Family: mail in {account} can be KEPT or passed on"
            text = (f"On {watch.clock(now())}, Family's {account} account had these, which keep mail or pass it, or what it says, on. "
                    f"A sign-in code can be read that way:\n{listed}{more}\n\nNothing should do this. Have it looked into now. This "
                    "comes every day until it is gone.")
        except Exception as error:  # noqa: BLE001
            print(json.dumps({"unseen": account, "why": watch.why(error)}))
            subject = f"Family: we couldn't check {account} for copies of mail"
            text = (f"On {watch.clock(now())}, this check couldn't look into Family's {account} account to see whether copies of mail "
                    "are kept. Have it looked into.")
        try:
            publish(make, subject, text)
        except Exception as error:  # noqa: BLE001
            failed += 1
            print(json.dumps({"unsent": account, "why": watch.why(error)}))
    if failed:
        raise RuntimeError(f"{failed} findings about mail are not sent")


def dispatch(event, make):
    if "Records" in event:
        read(event, make)
    elif event.get("source") == "aws.sts":
        from_main(event, make)
    elif event.get("mail"):
        mail(make)
    elif event.get("Event") != "s3:TestEvent":  # what S3 sends when the notification is made
        raise ValueError("an event this function doesn't know")


def waited(event, make):
    """An event from the queue. A run of the clock's that timed out is done with: the clock runs it again."""
    if not any(event.get(run) for run in ("collect", "retry", "mail")):
        dispatch(event, make)


def bring_home(make):
    """What us-east-1 couldn't forward joins this function's own queue, which has the alarm."""
    if not EAST:
        return
    queue = make("sqs", "us-east-1")
    for _ in range(10):
        waiting = queue.receive_message(QueueUrl=EAST, MaxNumberOfMessages=10, WaitTimeSeconds=2).get("Messages") or []
        if not waiting:
            return
        for one in waiting:
            make("sqs", None).send_message(QueueUrl=FAILED, MessageBody=one["Body"])
            queue.delete_message(QueueUrl=EAST, ReceiptHandle=one["ReceiptHandle"])


def one_client_each(make):
    """A client costs time to make: one of each for a run."""
    made = {}

    def client(service, region=None, **keys):
        name = (service, region, tuple(sorted(keys.items())))
        if name not in made:
            made[name] = make(service, region, **keys)
        return made[name]
    client.history = Once(client)
    return client


def handler(event, _context=None, make=watch.client):
    """The two scheduled runs that try again by themselves raise nothing: a failed event goes to the queue, and theirs don't
    belong there."""
    make = one_client_each(make)
    if event.get("collect") or event.get("retry"):
        try:
            if event.get("collect"):
                collect(make)
            else:
                try:
                    bring_home(make)
                finally:
                    watch.drain([(None, FAILED)], lambda waiting: waited(waiting, make), make)
        except Exception as error:  # noqa: BLE001
            print(json.dumps({"failed": sorted(event), "why": watch.why(error)}))
            return "failed"
        return "done"
    dispatch(event, make)
    return "done"
