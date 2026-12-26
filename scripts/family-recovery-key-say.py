#!/usr/bin/env python3
"""Say, after looking, how things stand with Family's recovery key. Two statements, in the account that holds the copies:

  terraform output -json family_recovery_key | python3 scripts/family-recovery-key-say.py family-stage rules on
  terraform output -json family_recovery_key | python3 scripts/family-recovery-key-say.py family-stage rules off
  terraform output -json family_recovery_key | python3 scripts/family-recovery-key-say.py family-stage opened '#1234' <the restore's id>

rules    since when the two organization rules hold, or that they are off. The function that hands out a session goes by it. "on" is said
         only if both are on the account as reviewed, and the one on who starts a restore too, scripts/family-recovery-key-check.py finds nothing, AWS refuses this
         very role three changes that change nothing, before that check and after it, and no entry in the two tables is strange or later than that moment. It counts from then: every program has to be
         accepted anew afterwards.
opened   that the run with this restore's id opened the newest set of copies whole under those rules, for an approved session that began after they were on. By what the
         run wrote down itself, once and locked, and by AWS's own record of that one session. One that took an older set, or lacked a key, doesn't count. That it was a copy
         which the service itself had sealed stands in the pull request '#1234'. The set is kept until a newer one was opened, for at most 20 days. The release checks
         of Family's identity service (dolphin-labs) let nobody but listed accounts sign in without this.

On an administration machine, with the management account's role. Whenever the rules go on or off, Terraform makes both unreadable. So does this,
first, and writes one again only after every look: if anything can't be seen, there is none, and both readers then refuse. README, "Family recovery
key", says when to run which.
"""
from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import re
import sys

HERE = Path(__file__).resolve().parent
REGION = "us-west-1"
ENVIRONMENT = {"family-stage": "stage", "family-prod": "production"}
# the manifest of a whole set, as modules/family-key-copies has it
SET = re.compile(r"copies/g[0-9]{6}/set/[0-9]{12}-[0-9]{12}-[0-9a-f]{32}")
RESTORE = re.compile(r"[A-Za-z0-9_-]{1,40}")
WHY = ("does-not-open", "wrong-hash", "part-missing", "entry-does-not-open")
DAY = timedelta(days=1)
UNREADABLE = json.dumps({"v": 1, "being": "looked at"})


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


check = module("family_recovery_key_check", HERE / "family-recovery-key-check.py")
look = module("family_recovery_key_look", HERE.parent / "modules/family-recovery-key/check.py")


class No(Exception):
    """What doesn't let the statement be made."""


def written(at):
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def moment(text):
    """What a record says, or long ago if it says nothing."""
    return datetime.fromisoformat(text.replace("Z", "+00:00")) if text else datetime.min.replace(tzinfo=timezone.utc)


def places(name):
    return {"rules": f"/family/{name}-recovery/rules", "opened": f"/family/{name}-recovery/ready", "set": f"/family/{name}-recovery/opened-set"}


def put(ssm, name, value):
    ssm.put_parameter(Name=name, Type="String", Overwrite=True, Value=value)


def attached(organizations, account, rules):
    """Which of these rules are on the account, by what they say. Whatever has a rule's name and another text stops this."""
    found = set()
    for kind in ("SERVICE_CONTROL_POLICY", "RESOURCE_CONTROL_POLICY"):
        more = {}
        while True:
            page = organizations.list_policies_for_target(TargetId=account, Filter=kind, **more)
            for policy in page["Policies"]:
                if policy["Name"] in rules:
                    content = organizations.describe_policy(PolicyId=policy["Id"])["Policy"]["Content"]
                    if json.loads(content) != json.loads(rules[policy["Name"]]):
                        raise No(f"{policy['Name']} is not the reviewed one")
                    found.add(policy["Name"])
            if not page.get("NextToken"):
                break
            more = {"NextToken": page["NextToken"]}
    return found


def refused(change, **what):
    """Whether an organization rule refuses this change. As in modules/family-recovery-key/check.py; IAM's own code is the shorter one."""
    try:
        change(**what)
    except Exception as error:
        if look.code_of(error) in ("AccessDenied", "AccessDeniedException") and "explicit deny in a service control policy" in str(error):
            return True
        raise RuntimeError(f"the change was refused for another reason ({look.code_of(error) or type(error).__name__})") from None
    return False


def starts_hold(iam, ecs, name, key):
    """Whether the rule on who starts a restore refuses this very role two changes that change nothing: the length of a restore's sessions and the settings of the
    restores' cluster, each to what is there. In IAM and in the container service, since a rule needn't reach both at the same moment."""
    role, cluster = f"{name}-restore-keys", f"{name}-restores"
    held, reviewed = iam.get_role(RoleName=role)["Role"]["MaxSessionDuration"], key["restores"]["roles"][role]["seconds"]
    if held != reviewed:  # said here, since a change that went through must not wipe it away before the check sees it
        raise No(f"something was put in while the rules were off: {role}: its sessions may be longer or shorter than reviewed")
    found, = ecs.describe_clusters(clusters=[cluster], include=["SETTINGS"])["clusters"]
    settings = found.get("settings")
    if not settings:  # one that is made up could change something if it went through
        raise No("the settings of the restores' cluster can't be read")
    return refused(iam.update_role, RoleName=role, MaxSessionDuration=held) and refused(ecs.update_cluster_settings, cluster=cluster, settings=settings)


def hold(clients, name, key):
    # The rules are written down a moment before they reach every part of AWS. So this role asks for what they refuse.
    if not look.rules_hold(clients["logs"], {"LOG_GROUP": f"/aws/lambda/{name}-recovery-handout", "KEPT_DAYS": "365"}) or not starts_hold(clients["iam"], clients["ecs"], name, key):
        raise No("AWS doesn't refuse yet what the rules refuse: wait a few minutes and run this again")


def rules_are_on(clients, name, key):
    if f"{name}-restores" not in key["restores"]["rules"]:
        raise No("the rule on who may start a restore isn't there (family-restore-rules.tf)")
    if check.reviewed(json.dumps(key), name) is None:
        raise No("Terraform's output doesn't have everything that is compared")
    rules = {**key["rules"], **key["restores"]["rules"]}
    missing = set(rules) - attached(clients["organizations"], key["account"], rules)
    if missing:
        raise No(f"not on the account: {', '.join(sorted(missing))}")
    # Before the check as well as after it: what starts while it looks is then refused, or the look after it says that the rules went.
    hold(clients, name, key)
    found = check.check(clients, name, key)
    if found:
        raise No("something was put in while the rules were off: " + "; ".join(found))
    hold(clients, name, key)


def entries_after(functions, name, moment):
    """The rules keep even this role out of the tables. So the hourly look's function counts, whose code was compared just now."""
    asked = functions.invoke(FunctionName=f"{name}-recovery-check", Payload=json.dumps({"tables_after": int(moment.timestamp())}).encode())
    said = json.loads(asked["Payload"].read())
    if asked.get("FunctionError") or not isinstance(said, dict) or type(said.get("entries")) is not int:
        raise No("the two tables could not be looked at")
    return said["entries"]


def say_rules(clients, name, key, state, now):
    put(clients["ssm"], places(name)["opened"], UNREADABLE)  # it was opened under the rules as they were
    put(clients["ssm"], places(name)["rules"], UNREADABLE)
    if state == "on":
        rules_are_on(clients, name, key)
    elif attached(clients["organizations"], key["account"], key["rules"]):
        raise No("a rule is still on the account")
    at_once = now()
    if state == "on":
        # What others may have written there meanwhile doesn't count, and what was really opened stays kept.
        record(clients, name, *recorded(clients, name, key, at_once), at_once)
        strange = entries_after(clients["lambda"], name, at_once)
        if strange:
            raise No(f"{strange} entries in the two tables are strange, or later than now: see the check function's log and take the rules off to remove them")
    at = written(at_once)
    put(clients["ssm"], places(name)["rules"], json.dumps({
        "v": 1, "environment": ENVIRONMENT[name], "account": key["account"], "key": key["arn"], "rules": state, "since": at if state == "on" else None, "written_at": at}))
    return f"said: the rules are {state}" + (f" since {at}. Every program has to be accepted anew" if state == "on" else ". Only practice is handed out")


def openings(cloudtrail, name, key, since, approval, restore):
    """When the restore's role opened something with this key, by AWS's own records, in the session of this one approval for this one restore, and after `since`.
    Asked by the key, since anybody can fill the account's records with uses of other keys."""
    more = {}
    while True:
        page = cloudtrail.lookup_events(LookupAttributes=[{"AttributeKey": "ResourceName", "AttributeValue": key["arn"]}], StartTime=since, **more)
        for event in page["Events"]:
            record = json.loads(event["CloudTrailEvent"])
            who = record.get("userIdentity") or {}
            session = who.get("sessionContext") or {}
            issuer, attributes = session.get("sessionIssuer") or {}, session.get("attributes") or {}
            if record.get("eventName") == "Decrypt" and record.get("errorCode") is None and str(who.get("arn")).endswith(f":assumed-role/{name}-key-copies-restore/restore-{restore}") and key["arn"] in [r.get("ARN") for r in record.get("resources") or []] and \
                    issuer.get("arn") == f"arn:aws:iam::{key['account']}:role/{name}-key-copies-restore" and session.get("sourceIdentity") == f"approval-{approval}" and \
                    moment(attributes.get("creationDate")) > since:
                yield moment(record["eventTime"])
        if not page.get("NextToken"):
            return
        more = {"NextToken": page["NextToken"]}


def versions(s3, bucket, name):
    """Every version of this one object. Markers aren't among them."""
    found, more = [], {}
    while True:
        page = s3.list_object_versions(Bucket=bucket, Prefix=name, **more)
        found += [one for one in page.get("Versions") or [] if one["Key"] == name]
        if not page.get("IsTruncated"):
            return found
        more = {"KeyMarker": page["NextKeyMarker"], "VersionIdMarker": page["NextVersionIdMarker"]}


def result(s3, name, key, restore):
    """What the restore's program wrote down of its reading (dolphin-labs services/identity/restore/runner): once, under a lock, in a fixed form. Only a reading that
    opened the newest set whole counts, so one that took an older set, or lacked a key, doesn't quiet anybody."""
    place = {"Bucket": f"{name}-restore-records-{key['account']}", "Key": f"restore-reports/{restore}/opening"}
    # The first version: that one is locked. Only the bucket's policy refuses a second one or a marker over it, and that could be changed while the rules were off.
    held = versions(s3, place["Bucket"], place["Key"])
    if not held:
        raise No("the run wrote nothing down of its reading")
    first = min(reversed(held), key=lambda one: one["LastModified"])  # S3 gives whole seconds, and the newest first
    said = json.loads(s3.get_object(**place, VersionId=first["VersionId"])["Body"].read(10_000))
    if not isinstance(said, dict) or not isinstance(said.get("why"), list) or said.get("v") != 1 or said.get("restore") != restore or said.get("opened") not in ("whole", "older", "keys-missing", "none") or \
            not re.fullmatch(r"[0-9a-f]{32}", str(said.get("approval"))):
        raise No("what the run wrote down of its reading doesn't read")
    if said["opened"] != "whole" or said.get("purpose") not in ("trial", "restore"):
        why = ", ".join(one for one in WHY if one in said["why"])
        raise No(f"this reading doesn't count: {said['opened']}{f' ({why})' if why else ''}{'' if said.get('purpose') in ('trial', 'restore') else ', and nothing real was opened'}")
    if not SET.fullmatch(str(said.get("set"))) or said.get("passedOver") != 0 or said["why"]:
        raise No("what the run wrote down of its reading doesn't read")
    return said


def is_there(s3, name, key, manifest):
    """Whether the copies have this set, by its manifest, which is written last."""
    return bool(versions(s3, f"{name}-key-copies-{key['account']}", manifest))


def backed(clients, name, key, manifest, restore, now):
    """Whether a set in the record was really opened: it is there, the run says so, and AWS has a record of that run's session. The record can be written by others while the rules are off."""
    try:
        said = result(clients["s3"], name, key, restore)
        return said["set"] == manifest and is_there(clients["s3"], name, key, manifest) and \
            any(True for _ in openings(clients["cloudtrail"], name, key, now - 25 * DAY, said["approval"], restore))
    except (No, ValueError, TypeError, KeyError, AttributeError):  # whatever doesn't read backs nothing. If AWS doesn't answer, that is raised
        return False


def recorded(clients, name, key, now):
    """What the record of opened sets has that is backed: generation -> [set, restore]. And those that were let go of in the last 4 days: the purge has a day to end them, and the watcher judges a list of S3's that may be 3 days old."""
    try:
        said = json.loads(clients["ssm"].get_parameter(Name=places(name)["set"])["Parameter"]["Value"])
        held = {g: (one, said["restores"][g]) for g, one in said["sets"].items() if SET.fullmatch(one) and one.split("/")[1] == g and RESTORE.fullmatch(said["restores"][g])}
        gone = [[one, at] for one, at in said["before"] if SET.fullmatch(one) and timedelta(0) <= now - moment(at) <= 4 * DAY]
    except (ValueError, KeyError, TypeError, AttributeError):  # it doesn't read, so nobody's set stands in it
        held, gone = {}, []
    except Exception as error:
        if look.code_of(error) != "ParameterNotFound":
            raise
        held, gone = {}, []
    good = {g: one for g, one in held.items() if backed(clients, name, key, *one, now)}
    return good, gone + [[one, written(now)] for g, (one, _) in held.items() if g not in good]


def record(clients, name, held, gone, now):
    """For what deletes the copies (modules/family-key-copies/purge.py) and the watcher: the last opened set of each generation."""
    put(clients["ssm"], places(name)["set"], json.dumps({"v": 1, "at": written(now), "sets": {g: one for g, (one, _) in held.items()}, "restores": {g: restore for g, (_, restore) in held.items()}, "before": gone}))


def keep(clients, name, key, manifest, restore, now):
    if not is_there(clients["s3"], name, key, manifest):
        raise No("the set that the run opened isn't among the copies")
    held, gone = recorded(clients, name, key, now)
    generation, number = manifest.split("/")[1], lambda one: one.split("/")[3].split("-")[0]  # of one length, so they compare as text
    newer = generation not in held or number(held[generation][0]) < number(manifest)
    if newer and generation in held:
        gone.append([held[generation][0], written(now)])
    record(clients, name, {**held, generation: (manifest, restore)} if newer else held, gone, now)
    return f" The set {manifest} is kept until a newer one was opened, for at most 20 days" if newer else " A set as new or newer is kept already"


def say_opened(clients, name, key, where, now, restore):
    put(clients["ssm"], places(name)["opened"], UNREADABLE)
    settings = {"RULES": places(name)["rules"], "ENVIRONMENT": ENVIRONMENT[name], "ACCOUNT": key["account"], "KEY": key["arn"]}
    state, wrong = look.statement(clients["ssm"], settings, now().timestamp())
    if wrong or state != "on":
        raise No("; ".join(wrong) or "the rules are off")
    rules_are_on(clients, name, key)
    said = result(clients["s3"], name, key, restore)
    since = json.loads(clients["ssm"].get_parameter(Name=places(name)["rules"])["Parameter"]["Value"])["since"]
    began = moment(since)
    opened = max((at for at in openings(clients["cloudtrail"], name, key, began, said["approval"], restore) if began < at <= now()), default=None)
    if opened is None:
        raise No(f"AWS has no record that this run's session, from after {since}, opened anything with this key. A record can take 15 minutes to appear")
    kept = keep(clients, name, key, said["set"], restore, now())  # first: if it fails, nothing was said yet
    put(clients["ssm"], places(name)["opened"], json.dumps({
        "v": 1, "environment": ENVIRONMENT[name], "account": key["account"], "key": key["arn"], "opened": written(opened), "opened_in": f"ejc3/aws{where}",
        "rules_since": since, "written_at": written(now()),
        # The version of dolphin-labs that the restore's program was built from. Production's release of the key service compares it with what it's about to put up: a newer service may write copies that an
        # older program refuses. None if the run didn't name one whole, and then nothing with other copied tables is released.
        "program": said["commit"] if re.fullmatch(r"[0-9a-f]{40}", str(said.get("commit"))) else None,
        # What is looser than the design in the test phase (family-test-phase.tf), in words. The release that lets anybody besides the owner's household in asks for an empty list.
        "loosened": key["loosened"]}))
    return f"said: the key opened the newest set whole, under the rules, on {written(opened)}.{kept}"


def real(key):
    import boto3

    # The management account's own role sees the rules; everything else is looked at in the account that holds the copies. The restores run in that same account, for
    # staging and for production (family-restore-tasks.tf), so all three rules are on it.
    session = boto3.client("sts").assume_role(RoleArn=key["admin_role"], RoleSessionName="family-recovery-key-say")["Credentials"]
    there = dict(region_name=REGION, aws_access_key_id=session["AccessKeyId"], aws_secret_access_key=session["SecretAccessKey"], aws_session_token=session["SessionToken"])
    return {"organizations": boto3.client("organizations"), **{one: boto3.client(one, **there) for one in ("batch", "cloudtrail", "ecs", "events", "iam", "kms", "lambda", "logs", "s3", "sns", "ssm")}}


def main(arguments, text, connect=real, now=lambda: datetime.now(timezone.utc)):
    fits = len(arguments) in (3, 4) and arguments[0] in ENVIRONMENT and (
        arguments[1] == "rules" and arguments[2] in ("on", "off") and len(arguments) == 3 or
        arguments[1] == "opened" and len(arguments) == 4 and re.fullmatch(r"#\d{4,}", arguments[2]) and RESTORE.fullmatch(arguments[3]))
    try:
        key = json.loads(text)["stage" if arguments[0] == "family-stage" else "prod"] if fits else None
        whole = bool(key and all(key[part] for part in ("account", "admin_role", "arn", "code", "restores", "roles")) and isinstance(key["loosened"], list)) and len(key["rules"]) == 2
    except (ValueError, KeyError, TypeError):
        whole = False
    if not whole:
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    name, what, how, *restore = arguments
    try:
        print((say_rules if what == "rules" else say_opened)(connect(key), name, key, how, now, *restore))
    except Exception as error:
        print(f"NOT SAID: {error}. Until this has run to its end, nothing is handed out and nobody but listed accounts can sign in.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], sys.stdin.read()))
