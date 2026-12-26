"""family-watch-accounts: tells the owner, in plain sentences, what is done inside Family's production and backup accounts.

family-watch watches the organization's rules from outside. This reads what AWS records inside the two accounts, from the
organization's trail (family-watch-accounts.tf). It is two functions:

reader  gets each new file of the trail, picks the records that matter (judge) and writes each into the table, once, by account and
        event id. One caller's refused or failed tries at one call in one minute are one row with a count. It sends nothing.
sender  runs every 5 minutes, one at a time, and makes at most two messages for an account of the rows not told yet:
          apply  what the jumpbox applied, once nothing new has come for 15 minutes, or after an hour. "Expected" only if all of it
                 lies in a time that scripts/family-announce.sh named.
          rest   everything else, never "Expected": once an hour, but at the next run if something went through or root did something.
        At most 6 an hour for an account, and what is held back is in the next one. Only something grave (GRAVE) is held back by nothing.

What matters: any change in IAM, the mail service (never a send) or CloudTrail; whatever is done to a table with the locks on the keys of
Family's households itself (never a lock that is read or written in it), such as a change of its own policy, a backup or a table put back
to an earlier state; the end, the switching off, the policy and the lending of any encryption key there, and what keeps a bucket's
files as they are (its policy, lock, end of files, versions, copies elsewhere); anybody but the jumpbox taking on an applying role;
anybody taking on a role that IAM Identity Center gives a person; root's powers taken from the main account (AssumeRoot), and anything
root does; any sign-in to AWS's website; leaving the organization or closing the account; and refused tries at these. Never a read,
nor what an AWS service does by itself.

And, wherever KEY_COPIES names them, everything about the key that opens the copies of Family's encryption keys: each use of it, and each
change or refused try at the key, its roles, its functions, its table and the bucket of the copies. In staging that is all that is told:
other changes there are nobody's news (NARROW).

An applying role's name doesn't say who used it, so each taking of one is noted: a digest of its access key's id, and whether it was
the jumpbox. Records come in any order: a change whose session wasn't seen waits 15 minutes for that, and is then part of the rest.

What is being sent is noted first, and isn't sent again within the hour. So a row that can't be marked as told comes again after an
hour, not every 5 minutes. If the table doesn't take that note, nothing is sent, and the alarms say so.

family-watch.py comes in the same zip as family_watch: who, clock, announced and the rest are its own.
"""

import datetime
import functools
import gzip
import hashlib
import json
import os
import re
import time
import urllib.parse
from types import SimpleNamespace

import family_watch as watch

TOPIC = os.environ.get("SNS_TOPIC_ARN", "")
ACCOUNTS = json.loads(os.environ.get("ACCOUNTS", "{}") or "{}")  # {"<account id>": "production"}
APPLIERS = json.loads(os.environ.get("APPLIERS", "{}") or "{}")  # {"production": ["<role name>", ...]}
JUMPBOX_ID = os.environ.get("JUMPBOX_ID", "")  # the unique id of the jumpboxes' role
JUMPBOXES = json.loads(os.environ.get("JUMPBOXES", "[]") or "[]")  # their instance ids: the role's session names there
READERS = json.loads(os.environ.get("MAIL_READERS", "{}") or "{}")  # {"production": "<role to look with>"}
MAIL_REGION = os.environ.get("MAIL_REGION", "")
HEARTBEAT = os.environ.get("HEARTBEAT", "")  # the name of the role without rights, in both accounts
TABLE = os.environ.get("TABLE", "")
# What opens or keeps the copies of Family's encryption keys: {"staging": {"key": "<its ARN>", "roles": {"restore": "<role>", ...}, "prefixes": ["<what the names of all that belongs to it begin with>"],
#   "callers": {"<function>": ["<role that calls it>"]}, "tables": ["<role that uses the tables>"], "look": {"roles", "log", "days"}}}
KEY_COPIES = json.loads(os.environ.get("KEY_COPIES", "{}") or "{}")
NARROW = json.loads(os.environ.get("NARROW", "[]") or "[]")  # accounts of which only that is told
QUIET, HOUR, KEPT = 15 * 60, 3600, 14 * 86400
LOOKS, PAUSE = 3, 20  # how often the daily look is tried in one run, and the seconds between: AWS answers some of its calls once a second
MOST = 6  # messages an hour for one account
LARGEST = 3000  # rows in one message: what an hour's messages held is noted in one item of the table, of 400 KB at most
SHOWN, TARGETS = 15, 5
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
# The tables with the locks (modules/family-key-locks), by the end of their name. A deleted household stays deleted because nobody can put such a
# table back to an earlier state: the organization's rule refuses that, and backups and exports with it. So a try is news, and one that went through all the more.
LOCKS = "-key-locks"
_LOCKS = "a table with the locks on the keys of Family's households"
_BACK = ("put", "PUT", f"{_LOCKS} back to an earlier state, or make one from a copy")
_COPY = ("copy", "COPIED", _LOCKS)
LOCK_WORDS = {
    "PutResourcePolicy": ("change", "CHANGED", f"who may use {_LOCKS}"), "DeleteResourcePolicy": ("take", "TOOK", f"away the rule on who may use {_LOCKS}"),
    "UpdateContinuousBackups": ("change", "CHANGED", f"whether {_LOCKS} can be put back to an earlier state"),
    "RestoreTableToPointInTime": _BACK, "RestoreTableFromBackup": _BACK, "ImportTable": _BACK, "CreateBackup": _COPY, "ExportTableToPointInTime": _COPY,
    "StartBackupJob": _COPY, "StartRestoreJob": _BACK,  # by the service AWS Backup
    "CreateTable": ("make", "made", _LOCKS), "DeleteTable": ("delete", "DELETED", _LOCKS), "UpdateTable": ("change", "CHANGED", _LOCKS),
}
# The calls that touch single locks. AWS marks their records as data events; by their names as well, so that a record without that mark floods nobody.
LOCK_CALLS = {"BatchExecuteStatement", "BatchGetItem", "BatchWriteItem", "ConditionCheckItem", "DeleteItem", "ExecuteStatement", "ExecuteTransaction", "GetItem", "PutItem", "Query", "Scan",
              "TransactGetItems", "TransactWriteItems", "UpdateItem"}
# Every key and every bucket of the two accounts, whatever they are for: the daily copies of Family's database hang on one of each (modules/family-backup). By these names alone,
# since each use of a key is a call as well. The names are CloudTrail's, which for a bucket aren't always the call's own (Amazon S3 User Guide, "Amazon S3 CloudTrail events").
_LOANS = ("change", "changed", "whom an encryption key is lent to")
ANY_KEY = {
    "ScheduleKeyDeletion": ("ask for", "ASKED FOR", "the end of the encryption key {key}. Nothing locked with it opens from now on, and it is gone for good on its day unless that is called off"),
    "DisableKey": ("switch off", "SWITCHED OFF", "the encryption key {key}. Until it is on again, nothing locked with it opens"),
    "PutKeyPolicy": ("change", "CHANGED", "who may use the encryption key {key}"), "CreateGrant": ("lend", "LENT", "somebody the encryption key {key}"),
    "RevokeGrant": _LOANS, "RetireGrant": _LOANS, "CancelKeyDeletion": ("call off", "called off", "the end of the encryption key {key}. It still has to be switched on again"),
    "EnableKey": ("switch on", "switched on", "the encryption key {key}"), "UpdatePrimaryRegion": ("change", "changed", "in which part of the country the encryption key {key} is kept first"),
}
_END = ("change", "CHANGED", "when files in the bucket {bucket} are deleted")
_OPEN = ("change", "CHANGED", "whether the bucket {bucket} can be opened to everybody")
_ELSEWHERE = ("change", "CHANGED", "whether files of the bucket {bucket} are copied elsewhere")
_LOCKED = ("change", "changed", "how files in the bucket {bucket} are encrypted")
ANY_BUCKET = {
    "PutBucketPolicy": ("change", "CHANGED", "who may use the bucket {bucket}"), "DeleteBucketPolicy": ("take", "TOOK", "away the rule on who may use the bucket {bucket}"),
    "PutBucketAcl": ("change", "CHANGED", "who may use the bucket {bucket}"), "PutBucketOwnershipControls": ("change", "changed", "whose the files in the bucket {bucket} are"),
    "PutBucketObjectLockConfiguration": ("change", "CHANGED", "how long new files in the bucket {bucket} can't be deleted"),
    "PutBucketLifecycle": _END, "PutBucketLifecycleConfiguration": _END, "DeleteBucketLifecycle": _END,
    "PutBucketVersioning": ("change", "CHANGED", "whether the bucket {bucket} keeps older versions of its files"),
    "PutBucketReplication": _ELSEWHERE, "DeleteBucketReplication": _ELSEWHERE, "PutBucketEncryption": _LOCKED, "DeleteBucketEncryption": _LOCKED,
    "PutBucketPublicAccessBlock": _OPEN, "DeleteBucketPublicAccessBlock": _OPEN,
    "PutAccountPublicAccessBlock": ("change", "CHANGED", "whether buckets of {place} can be opened to everybody"), "DeleteAccountPublicAccessBlock": ("change", "CHANGED", "whether buckets of {place} can be opened to everybody"),
    "DeleteBucket": ("delete", "DELETED", "the bucket {bucket}"),
}
_KEY = "the key that opens the copies of Family's encryption keys"
_LENT = ("lend", "LENT", f"somebody {_KEY}")
KEY_WORDS = {
    "Decrypt": ("open", "OPENED", "copies of Family's encryption keys"),
    "ReEncrypt": ("seal", "SEALED", "copies of Family's encryption keys to another key"),
    "PutKeyPolicy": ("change", "CHANGED", f"who may use {_KEY}"),
    "CreateGrant": _LENT, "RevokeGrant": ("change", "changed", f"whom {_KEY} is lent to"), "RetireGrant": ("change", "changed", f"whom {_KEY} is lent to"),
    "DisableKey": ("switch off", "SWITCHED OFF", f"{_KEY}. Until it is on again, Family can't be restored from them"),
    "ScheduleKeyDeletion": ("ask for", "ASKED FOR", f"the end of {_KEY}. It opens nothing from now on, and is gone for good on its day unless that is called off"),
    "CancelKeyDeletion": ("call off", "called off", f"the end of {_KEY}. It still has to be switched on again"),
    "EnableKey": ("switch on", "switched on", _KEY),
}
# Reading of the key that Terraform does at every plan. Anything else that AWS calls reading is a use.
KEY_LOOKS = ("DescribeKey", "GetKeyLastUsage", "GetKeyPolicy", "GetKeyRotationStatus", "GetPublicKey", "List")
KEY_GRAVE = {"ReEncrypt", "PutKeyPolicy", "CreateGrant", "DisableKey", "ScheduleKeyDeletion"}
KEY_ROLES = {"restore": "that opens the copies of Family's encryption keys", "operator": "that approves a restore of Family's encryption keys",
             "key_end": "that can ask for the end of the key to the copies of Family's encryption keys",
             "mend": "that sets the password and the hardware keys of your own sign-in for restores"}
APPROVED = "approval-"  # what the approval function calls each session, and AWS records with whatever is done in it
# First in a message, and held back by no limit: these can end what this check sees, the rules that hold there, or what a key keeps readable.
GRAVE = {"DisableKey", "ScheduleKeyDeletion", "StopLogging", "DeleteTrail", "UpdateTrail", "PutEventSelectors", "LeaveOrganization", "CloseAccount", "AssumeRoot"}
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
    """An AWS service acting on its own, also when AWS writes it down as the account's root user. invokedBy alone doesn't say that: it
    is also there when a service acts with a person's session, as CloudFormation does, and was there for people on AWS's website."""
    kind = identity.get("type")
    return (kind == "AWSService" or record.get("eventType") == "AwsServiceEvent"
            or ":role/aws-service-role/" in str(issuer(identity).get("arn"))
            or identity.get("invokedBy") not in (None, "", "signin.amazonaws.com")
            and kind not in ("AssumedRole", "IAMUser", "AWSAccount", "FederatedUser"))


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


def names_in(record):
    """Every name in what was asked, in what AWS says it touched, and in what it says it refused."""
    asked = record.get("requestParameters")
    values = [one for value in (asked if isinstance(asked, dict) else {}).values() for one in (value if isinstance(value, list) else [value])]
    said = [value for value in values if isinstance(value, str)]
    said += [str(one.get("ARN") or one.get("arn")) for one in record.get("resources") or []] + [str(refused_resource(record))]
    return {part for value in said for part in re.split(r"[/:]", value)}


def guarded(record, account):
    """Of those, what belongs to the copies: a role, a function, an alarm, a log, the table, a bucket."""
    return sorted(name for name in names_in(record) if name.startswith(tuple(KEY_COPIES[account]["prefixes"])))


def key_copies(record, account):
    """What this record has to do with the copies of Family's encryption keys: "key", "use" of it, "role" (taking on one that matters),
    "change" of what guards or ends them, "asked" (somebody else's call of what approves and hands out, or a look into its tables), or None."""
    ours = KEY_COPIES.get(account)
    if not ours:
        return None
    service, name = str(record.get("eventSource") or "").split(".")[0], str(record.get("eventName") or "")
    names = names_in(record)
    if service == "kms":
        if ours["key"].rsplit("/", 1)[-1] not in names or name.startswith(KEY_LOOKS):
            return None
        if name == "Decrypt":  # whatever else the record says or leaves out
            return "use"
        return "key" if name in KEY_WORDS or not str(record.get("readOnly")).lower() == "true" else "use"
    if not guarded(record, account):
        return None
    if service == "sts":
        return "role" if names & set(ours["roles"].values()) else None
    if service == "logs" and name == "CreateLogStream":  # each function does it, every time AWS starts it afresh
        return None
    refused = any(word in str(record.get("errorCode") or "") for word in watch.REFUSED)
    if record.get("eventCategory") == "Data":
        return None if by_its_own(record, account, ours) and not refused else "asked"
    look, asked = ours.get("look") or {}, record.get("requestParameters") or {}
    if service == "logs" and name == "PutRetentionPolicy" and look and here(record, account) in look["roles"] and \
            (refused or (asked.get("logGroupName"), asked.get("retentionInDays")) == (look["log"], look["days"])):
        return None  # the hourly look, or a hand-out's own: the rules refuse it, or it changes nothing. If it goes through and shouldn't, its own alarm says so
    reading = str(record.get("readOnly")).lower() == "true" or record.get("readOnly") is None and name.startswith(READS)
    return None if reading else "change"


def lock_table(record):
    """Something done to a table with the locks itself. A lock that is read or written is a data event, and nobody's news."""
    return record.get("eventSource") in ("dynamodb.amazonaws.com", "backup.amazonaws.com") and record.get("eventCategory") != "Data" and record.get("eventName") not in LOCK_CALLS and \
        any(name.endswith(LOCKS) for name in names_in(record))


def kept(record):
    """What is said of a change of any encryption key or bucket, or None if this is no such change."""
    return {"kms.amazonaws.com": ANY_KEY, "s3.amazonaws.com": ANY_BUCKET}.get(record.get("eventSource"), {}).get(record.get("eventName"))


def here(record, account):
    """The name of the role in that account that asked, or None."""
    role = issuer(record.get("userIdentity") or {})
    return role.get("userName") if ACCOUNTS.get(str(role.get("accountId"))) == account else None


def by_its_own(record, account, ours):
    """Whether a function was called by the role that calls it, or a table used by a function."""
    if str(record.get("eventSource")).startswith("lambda."):
        return any(here(record, account) in roles for function, roles in (ours.get("callers") or {}).items() if function in names_in(record))
    return here(record, account) in (ours.get("tables") or [])


def approved(identity, account):
    """The restore's own role, in a session that the approval function named. Another role may call its session what it likes."""
    role = issuer(identity)
    return role.get("userName") == KEY_COPIES[account]["roles"]["restore"] and ACCOUNTS.get(str(role.get("accountId"))) == account and str((identity.get("sessionContext") or {}).get("sourceIdentity") or "").startswith(APPROVED)


def judge(record, account):
    """What judge_any says, but for the copies of Family's encryption keys, of which everything is told."""
    about = key_copies(record, account)
    if about is None:
        found = judge_any(record, account)
        # staging: only who took on the applying role is noted, so that an apply can be known by it
        return ({"note": found["note"]} if found and found.get("note") else None) if account in NARROW else found
    identity, name, error = record.get("userIdentity") or {}, str(record.get("eventName")), str(record.get("errorCode") or "")
    if about in ("role", "change") and by_itself(record, identity) and not error:
        return None
    refused = any(word in error for word in watch.REFUSED)
    applier = applying(identity, account)
    if error and not refused and (applier or jumpbox(identity)):
        return None  # as below: it changed nothing, and Terraform tries again
    # nobody can use the key without an approval, so a use without one means that something here no longer holds
    grave = not error and (name in KEY_GRAVE and about == "key" or about == "use" and not approved(identity, account))
    return {"tell": True, "about": about, "grave": grave, "refused": refused, "error": bool(error),
            "apply": applier and not error and not grave and about in ("key", "change")}


def judge_any(record, account):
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
    root = identity.get("type") == "Root" and not by_itself(record, identity)
    changes = source in ("iam.amazonaws.com", "cloudtrail.amazonaws.com") or \
        source.startswith(("ses.", "mailmanager.")) and not name.startswith("Send") or lock_table(record) or kept(record) is not None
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
        if by_itself(record, identity) and not applies or ours and not refused:  # no service has a reason to take on an applying role
            return quiet
        if failed and not refused and ours:
            return None
        return {**found, **(quiet or {})}
    if not (root or signin or leaving or centre) and by_itself(record, identity):
        return None
    if not (signin or leaving) and (reading or not (changes or root)):
        return None
    applier = applying(identity, account)
    if failed and not refused and not leaving and (applier or jumpbox(identity)):
        return None  # it changed nothing, and Terraform tries again
    found["apply"] = applier and changes and not failed and name not in GRAVE  # that is told at once, and never as expected
    return found


def short(value):
    text = " ".join(str(value or "").split())[:60]
    return f'"{text}"' if text else UNNAMED


def mail_name(value):
    """What a call of the mail service was about, for a message. A person's address is not named: a domain is."""
    return "(an email address, not named here)" if "@" in str(value or "") else short(value)


def done(record, account):
    """(after "tried to", in the past, the rest)."""
    service = str(record.get("eventSource") or "").split(".")[0]
    name, asked = str(record.get("eventName")), record.get("requestParameters") or {}
    place = f"Family's {account} account"
    if signed_in(record):
        return SIGN_INS.get(name) or ("make", "made", f'the call "{name}" (signing in)')
    about = key_copies(record, account)
    if about in ("key", "use"):
        base, past, rest = KEY_WORDS.get(name) or ("make", "made", f'the call "{name}" on {_KEY}')
        return base, past, rest + (", with an approval" if about == "use" and approved(record.get("userIdentity") or {}, account) else "")
    if about == "role":
        kinds = {role: kind for kind, role in KEY_COPIES[account]["roles"].items()}
        return "take on", "took on", f"the role {KEY_ROLES[kinds[sorted(names_in(record) & set(kinds))[0]]]}"
    if about == "asked":
        return "use", "used", f"what approves the opening of the copies of Family's encryption keys: {short(guarded(record, account)[0])} ({name})"
    if about == "change" and service != "iam":
        return "change", "changed", f"what keeps the copies of Family's encryption keys: {short(guarded(record, account)[0])} ({re.sub(r'20[0-9]{6}(v[0-9])?$', '', name)})"
    if lock_table(record):
        return LOCK_WORDS.get(name) or ("make", "made", f'the call "{name}" on {_LOCKS}')
    if kept(record):
        base, past, rest = kept(record)
        key = asked.get("keyId") or next((r.get("ARN") for r in record.get("resources") or [] if r.get("ARN")), None) or refused_resource(record)
        return base, past, rest.format(place=place, key=short(str(key or "").rsplit("/", 1)[-1]), bucket=short(asked.get("bucketName") or refused_resource(record)))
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
    by = {key: short(value) for key, value in named.items()}
    if service == "ses":
        by["address"] = mail_name(named["address"])
    return words[0], words[1], words[2].format(place=place, **by)


def actor(record, account):
    identity = record.get("userIdentity") or {}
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
    if identity.get("type") == "AWSService":
        return f"Something let in through an AWS service ({identity.get('invokedBy') or 'AWS does not say which'})"
    if identity.get("type") == "AWSAccount":
        role, _, session = str(identity.get("principalId") or "").partition(":")
        if JUMPBOX_ID and role == JUMPBOX_ID:
            return f"Somebody with the jumpbox's role, not on one of the jumpboxes (session {short(session)}),"
        return f"Somebody from another account (session {short(session)})" if session else "Somebody from another account"
    return watch.who(identity)


def caller(identity):
    """Who to count the tries of. A role is one caller whatever it calls its sessions."""
    return issuer(identity).get("arn") or str(identity.get("principalId") or identity.get("arn") or identity.get("type")).partition(":")[0]


def target(record):
    """What a try was at, by name: a list of one, or of none."""
    asked = record.get("requestParameters")
    asked = asked if isinstance(asked, dict) else {}
    keys = ("roleName", "userName", "policyArn", "policyName", "emailIdentity", "identity", "domain", "emailAddress",
            "configurationSetName", "functionName", "bucketName", "tableName", "targetTableName", "resourceArn", "tableArn", "keyId", "name", "trailName", "archiveName", "archiveId", "roleArn", "targetPrincipal")
    named = next((asked[key] for key in keys if asked.get(key)), None) or refused_resource(record)
    last = str(named).rsplit("/", 1)[-1]
    by = mail_name if str(record.get("eventSource") or "").startswith("ses.") else short
    return [by(last)] if named else []


def describe(record, account, found):
    """The row for one record. rank: -1 for what is grave and went through, 0 for anything else that did, 1 for what root did or
    tried, 2 for any other try."""
    identity, call = record.get("userIdentity") or {}, f"{record.get('eventName')} ({record.get('eventSource')})"
    base, past, rest = done(record, account)
    root, grave = identity.get("type") == "Root", found.get("grave") or record.get("eventName") in GRAVE and not found["error"]
    if root and found["error"] and signed_in(record):
        root, rest = False, rest + " as the root user"  # anybody can try that
    row = {"at": watch.when(record["eventTime"]).isoformat(), "who": actor(record, account), "what": f"{past} {rest}", "call": call,
           "rank": -1 if grave else 1 if root else 2 if found["error"] else 0, "targets": []}
    # What may stand as one row with a count: never two of another rank, and nothing that a caller can name, such as its source identity,
    # makes a use look like a try.
    alike = lambda kind, *more: digest(json.dumps([kind, row["rank"], caller(identity), call, *more]))
    if found["error"]:
        row.update(what=f"tried to {base} {rest}, and " + ("AWS refused it" if found["refused"] else "it didn't work"),
                   same=alike("try", found["refused"]), targets=target(record))
    elif found.get("about") == "use":  # a restore opens hundreds of objects: one line with a count, a minute and a caller
        row["same"] = alike("use", approved(identity, account), (identity.get("sessionContext") or {}).get("sourceIdentity"))
    if found["apply"]:
        row["session"] = digest(identity.get("accessKeyId"))
    return row


def each(do, *things):
    """Every one of them, whatever happens to another. Raises at the end if one failed."""
    failed = 0
    for thing in things:
        try:
            do(thing)
        except Exception as error:  # noqa: BLE001
            failed += 1
            print(json.dumps({"failed": str(thing), "why": watch.why(error)}))
    if failed:
        raise RuntimeError(f"{failed} failed")


def count(make, name, **more):
    make("cloudwatch").put_metric_data(Namespace="Family/Watch", MetricData=[{"MetricName": name, "Value": 1, "Unit": "Count", **more}])


# ---------------------------------------------------------------- the table: items by id, and rows by account until they are told
def put(table, name, value, account=None, **condition):
    item = {"id": {"S": name}, "row": {"S": json.dumps(value)}, "expires": {"N": str(int(now().timestamp()) + KEPT)}}
    table.put_item(TableName=TABLE, Item={**item, "untold": {"S": account}} if account else item, **condition)


def put_once(table, name, value, account=None):
    """Leaves alone what is there: the same record again changes nothing."""
    try:
        put(table, name, value, account, ConditionExpression="attribute_not_exists(id)")
    except Exception as error:  # noqa: BLE001
        if "ConditionalCheckFailedException" not in watch.why(error):
            raise


def get(table, name):
    item = table.get_item(TableName=TABLE, Key={"id": {"S": name}}, ConsistentRead=True).get("Item")
    return json.loads(item["row"]["S"]) if item else None


def untold(table, account):
    asked, rows, more = {}, [], True
    while more:
        page = table.query(TableName=TABLE, IndexName="untold", KeyConditionExpression="untold = :account",
                           ExpressionAttributeValues={":account": {"S": account}}, **asked)
        rows += [{**json.loads(item["row"]["S"]), "item": item, "id": digest(item["id"]["S"])[:12]} for item in page["Items"]]
        more = asked["ExclusiveStartKey"] = page.get("LastEvaluatedKey")
    return rows


def mark(table, rows):
    """As told: the same items without the account they wait for. The table may leave part of a call undone."""
    left, tries = [{"PutRequest": {"Item": {k: v for k, v in row["item"].items() if k != "untold"}}} for row in rows], 0
    while left:
        undone = table.batch_write_item(RequestItems={TABLE: left[:25]}).get("UnprocessedItems", {}).get(TABLE, [])
        left, tries = undone + left[25:], tries + 1 if undone else 0
        if tries > 5:
            raise RuntimeError("the table is too busy")
        time.sleep(0.05 * 2 ** tries if tries else 0)


# ---------------------------------------------------------------- the reader
def gather(records, account):
    """What a file holds for the owner: {session: who took it}, {id: row}, and when each heartbeat was."""
    sessions, groups, beats = {}, {}, []
    for record in records:
        event = str(record.get("eventID") or digest(json.dumps(record, sort_keys=True)))
        try:
            if record.get("eventName") == "AssumeRole" and role_asked(record) == HEARTBEAT and not record.get("errorCode"):
                beats.append(watch.when(record["eventTime"]))
            found = judge(record, account) or {}
            sessions.update([found["note"]] if found.get("note") else [])
            if not found.get("tell"):
                continue
            row = describe(record, account, found)
        except Exception as error:  # noqa: BLE001
            print(json.dumps({"undescribed": event, "why": watch.why(error)}))
            row = {"at": now().isoformat(), "who": "Somebody", "what": "did something that this check couldn't put into words",
                   "call": "not described", "rank": 0, "targets": []}
        group = groups.setdefault((row["same"], row["at"][:16]) if "same" in row else event, {**row, "events": set()})
        group["events"].add(event)
        group["targets"] = list(dict.fromkeys(group["targets"] + row["targets"]))[:TARGETS]
    rows = {}
    for group in sorted(groups.values(), key=lambda g: g["rank"]):
        events = sorted(group.pop("events"))
        name = events[0] if len(events) == 1 else digest(" ".join(events))  # the same file again makes the same names
        rows[name] = {**group, "n": len(events), "event": events[0], "seen": now().timestamp()}
    return sessions, rows, beats


def read(event, make):
    """S3 names a new file, or the queue brings back what S3 sent. Raises if one couldn't be read or kept; again does no harm."""
    def file(place):
        bucket, key = place
        account = ACCOUNTS[key.split("/")[3]]  # cloudtrail/AWSLogs/<organization>/<account>/CloudTrail/...
        body = make("s3").get_object(Bucket=bucket, Key=key)["Body"].read()
        sessions, rows, beats = gather(json.loads(gzip.decompress(body))["Records"], account)
        items = {f"session#{account}#{session}": (by,) for session, by in sessions.items()}
        items.update({f"{account}#{name}": (row, account) for name, row in rows.items()})
        each(lambda name: put_once(make("dynamodb"), name, *items[name]), *items)
        for beat in beats:
            count(make, "HeartbeatRead", Timestamp=beat, Dimensions=[{"Name": "Account", "Value": account}])

    if event.get("Event") == "s3:TestEvent":  # S3 sends it once, when the notification is made
        return
    files = [one["s3"] for outer in event["Records"]
             for one in (json.loads(outer["body"])["requestPayload"]["Records"] if "body" in outer else [outer])]
    each(file, *[(one["bucket"]["name"], urllib.parse.unquote_plus(one["object"]["key"])) for one in files])


# ---------------------------------------------------------------- the sender
def verdict(kind, moments, make):
    """(the end of the subject, the sentence): whether it was announced. Only an apply can be "Expected"."""
    end = "If you don't know why it happened, have it looked into now."
    try:
        pages = list(make("ssm").get_paginator("get_parameter_history").paginate(Name=watch.ANNOUNCED))  # read once for them all
        said = SimpleNamespace(get_paginator=lambda _: SimpleNamespace(paginate=lambda **_: pages))
        plans = [watch.announced(moment, lambda: said) for moment in moments]
    except Exception as error:  # noqa: BLE001 - say that, and not that nobody did
        print(json.dumps({"unread": "announcements", "why": watch.why(error)}))
        return ". Announced or not: we couldn't check", f"We couldn't check whether this was announced. {end}"
    named = "; ".join(dict.fromkeys(plan for plan in plans if plan))
    if kind == "apply" and all(plans):
        return ", as expected", f"Expected: {named}"
    partly = "Only part of it falls in an announced time" if kind == "apply" else "Something else was announced for that time"
    return ". Nobody announced this", f"NOBODY ANNOUNCED THIS. {end}" + (f" {partly}: {named}" if named else "")


def compose(account, kind, rows, make):
    """(subject, message) for these rows, in their order. Equal lines are joined."""
    lines = {}
    for row in rows:
        text = row["what"] if kind == "apply" else f"{row['who']} {row['what']}"
        line = lines.setdefault(row.get("same", text), {"text": text, "n": 0, "targets": {}})
        line["n"] += row["n"]
        line["targets"].update(dict.fromkeys(row["targets"]))
    listed, more = [], sum(row["n"] for row in rows)
    for line in list(lines.values())[:SHOWN]:
        at = ", ".join(list(line["targets"])[:TARGETS]) + (" and maybe others" if len(line["targets"]) >= TARGETS else "")
        listed.append(f"- {line['text']}" + (f" ({line['n']:,} times{at and f', at {at}'})" if line["n"] > 1 else ""))
        more -= line["n"]
    listed += [f"and {more:,} more"] if more else []
    moments = sorted({watch.when(row["at"]) for row in rows})
    first, last = watch.clock(moments[0]), watch.clock(moments[-1])
    span = first if first == last else f"from {first} to {last}"
    ending, said = verdict(kind, moments, make)
    if kind == "apply":
        subject = f"Family: an apply changed {account}"
        head = f"The owner's jumpbox applied {len(rows):,} change{'s' * (len(rows) > 1)} in Family's {account} account, {span}:"
    else:
        what = {-1: "something SERIOUS done", 0: "something done", 1: "the root user at work", 2: "refused or failed tries"}[rows[0]["rank"]]
        subject, head = f"Family: {what} in {account}", f"In Family's {account} account, {span}:"
    if any(row["seen"] - watch.when(row["at"]).timestamp() > HOUR or now().timestamp() - row["seen"] > HOUR + QUIET for row in rows):
        head = f"THIS MESSAGE IS LATE, or part of it: it got stuck on the way. {head}"
    events = ", ".join(f"{row['call']} {row['event']}" for row in rows[:3])
    return subject + ending, "\n".join([head, *listed]) + f"\n\n{said}\n\nFor whoever looks into it, the first of these: {events}."


def tell(account, make):
    """At most two messages of what this account has waiting. Raises if one couldn't be sent, or its rows not be marked."""
    table, stamp, noted = make("dynamodb"), now().timestamp(), f"sends#{account}"
    sends = [send for send in get(table, noted) or [] if send["at"] > stamp - HOUR]
    going = {name for send in sends for name in send["rows"]}
    took = functools.cache(lambda session: get(table, f"session#{account}#{session}"))
    waiting = {"apply": [], "rest": []}
    for row in untold(table, account):
        session = row.get("session")
        if row["id"] in going:
            continue
        if session and took(session) == "jumpbox":
            waiting["apply"].append(row)
        elif not session or took(session) or stamp - row["seen"] >= QUIET:
            who = row["who"] + (", in a session that the jumpbox wasn't seen to take," if session else "")
            waiting["rest"].append({**row, "who": who})
    seen = [row["seen"] for row in waiting["apply"]]
    due = {"apply": seen and (stamp - max(seen) >= QUIET or stamp - min(seen) >= HOUR),
           "rest": any(row["rank"] < 2 for row in waiting["rest"]) or "rest" not in [send["kind"] for send in sends]}

    def message(kind):
        rows = sorted(waiting[kind], key=lambda row: (row["rank"], row["at"]))[:LARGEST]
        if len(sends) >= MOST:
            rows = [row for row in rows if row["rank"] < 0]
        if not rows or not due[kind]:
            return
        subject, text = compose(account, kind, rows, make)
        entry = {"at": stamp, "kind": kind, "rows": [row["id"] for row in rows]}
        try:
            put(table, noted, [*sends, entry])
        except Exception:
            put(table, noted, sends)  # it may be there without an answer, and nothing went
            raise
        sends.append(entry)
        try:
            make("sns").publish(TopicArn=TOPIC, Subject=subject[:99], Message=text)
        except Exception as error:
            if "ReadTimeout" not in watch.why(error):  # then it may have gone, and waits an hour; else it goes at the next run
                sends.pop()
                put(table, noted, sends)
            raise
        print(json.dumps({"told": kind, "account": account, "rows": len(rows)}))
        mark(table, rows)
    each(message, "apply", "rest")


def send(event, make):
    """By the clock: the hourly heartbeat or the daily look at one account, or the messages."""
    if event.get("heartbeat"):
        make("sts").assume_role(RoleArn=event["heartbeat"], RoleSessionName="family-watch")
    elif event.get("mail"):
        mail(event["mail"], make)
    else:
        each(lambda account: tell(account, make), *sorted(ACCOUNTS.values()))
        make("sns").get_topic_attributes(TopicArn=TOPIC)  # the run is counted only if a message could go
        make("ssm").get_parameter_history(Name=watch.ANNOUNCED, MaxResults=1)
        count(make, "SenderRan")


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
    names = pages(receiving.list_identities, "Identities")
    for some in (names[n:n + 100] for n in range(0, len(names), 100)):
        for name, told in receiving.get_identity_notification_attributes(Identities=some)["NotificationAttributes"].items():
            for kind in ("Bounce", "Complaint", "Delivery"):
                if told.get(f"{kind}Topic") and (kind == "Delivery" or told.get(f"HeadersIn{kind}NotificationsEnabled")):
                    found.append(f"the sending address {short(name)} reports each {kind.lower()} to {short(told[f'{kind}Topic'].rsplit(':', 1)[-1])}, "
                                 "naming who it was for" + (" and the subject" if told.get(f"HeadersIn{kind}NotificationsEnabled") else ""))
    for archive in pages(manager.list_archives, "Archives"):
        going = ", which is being deleted and still holds what it kept" if archive.get("ArchiveState") == "PENDING_DELETION" else ""
        found.append(f"there is a store of mail copies called {short(archive.get('ArchiveName'))}{going}")
    return found


def look(account, make):
    """Tried again while there is time: a run that Lambda ends says nothing."""
    began = time.monotonic()
    for left in range(LOOKS - 1, -1, -1):
        try:
            return copies(account, make)
        except Exception as error:  # noqa: BLE001
            if not left or time.monotonic() - began > 60:
                raise
            print(json.dumps({"looking again": account, "why": watch.why(error)}))
            time.sleep(PAUSE)


def mail(account, make):
    """Says what it finds every time it looks, and says so if it can't look, tried three times."""
    try:
        found = look(account, make)
        print(json.dumps({"looked for copies of mail": account, "found": len(found)}))
        if not found:
            return
        listed = "\n".join(f"- {line}" for line in found[:SHOWN]) + (f"\nand {len(found) - SHOWN} more" if len(found) > SHOWN else "")
        subject = f"Family: mail in {account} can be KEPT or passed on"
        text = (f"On {watch.clock(now())}, Family's {account} account had these, which keep mail or pass it, or what it says, on. "
                f"A sign-in code can be read that way:\n{listed}\n\nNothing should do this. Have it looked into now. This comes every "
                "day until it is gone.")
    except Exception as error:  # noqa: BLE001
        print(json.dumps({"unseen": account, "why": watch.why(error)}))
        subject = f"Family: we couldn't check {account} for copies of mail"
        text = (f"On {watch.clock(now())}, this check couldn't look into Family's {account} account to see whether copies of mail "
                "are kept. Have it looked into.")
    make("sns").publish(TopicArn=TOPIC, Subject=subject, Message=text)


def handler(run):
    """Raises for Lambda to try again, without the error's own text, which may hold a key or an address."""
    def handle(event, _context=None, make=watch.client):
        try:
            run(event, functools.cache(make))  # one client of each for a run
        except Exception as error:  # noqa: BLE001
            print(json.dumps({"failed": run.__name__, "why": watch.why(error)}))
            raise RuntimeError("not all of it worked: the log says what") from None
    return handle


reader, sender = handler(read), handler(send)
