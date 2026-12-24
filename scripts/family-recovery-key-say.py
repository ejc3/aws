#!/usr/bin/env python3
"""Say, after looking, how things stand with Family's recovery key. Two statements, in the account that holds the copies:

  terraform output -json family_recovery_key | python3 scripts/family-recovery-key-say.py family-stage rules on
  terraform output -json family_recovery_key | python3 scripts/family-recovery-key-say.py family-stage rules off
  terraform output -json family_recovery_key | python3 scripts/family-recovery-key-say.py family-stage opened '#1234'

rules    since when the two organization rules hold, or that they are off. The function that hands out a session goes by it. "on" is said
         only if both are on the account as reviewed, scripts/family-recovery-key-check.py finds nothing, and AWS refuses this very
         role a harmless change. It counts from that moment: every program has to be accepted anew afterwards.
opened   that a copy was opened with this key under those rules, by AWS's own record of it. The release checks of Family's identity
         service (dolphin-labs) let nobody but listed accounts sign in without it. '#1234' is the pull request with the results.

On an administration machine, with the management account's role. Each statement is first made unreadable, and written again only after every look:
if anything can't be seen, there is none, and both readers then refuse. README, "Family recovery key", says when to run which.
"""
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import re
import sys

HERE = Path(__file__).resolve().parent
REGION = "us-west-1"
ENVIRONMENT = {"family-stage": "stage", "family-prod": "production"}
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


def places(name):
    return {"rules": f"/family/{name}-recovery/rules", "opened": f"/infra/{name}/recovery-key-ready"}


def put(ssm, name, value):
    ssm.put_parameter(Name=name, Type="String", Overwrite=True, Value=value)


def attached(organizations, account, rules):
    """Which of the two rules are on the account, by what they say. Whatever has a rule's name and another text stops this."""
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


def rules_are_on(clients, name, key):
    if attached(clients["organizations"], key["account"], key["rules"]) != set(key["rules"]):
        raise No("the two rules are not both on the account")
    found = check.check(clients, name, key["arn"], key["code"])
    if found:
        raise No("something was put in while the rules were off: " + "; ".join(found))
    # The rules are written down a moment before they reach every part of AWS. So this role asks for what they refuse.
    if not look.rules_hold(clients["logs"], {"LOG_GROUP": f"/aws/lambda/{name}-recovery-handout", "KEPT_DAYS": "365"}):
        raise No("AWS doesn't refuse yet what the rules refuse: wait a few minutes and run this again")


def say_rules(clients, name, key, state, now):
    put(clients["ssm"], places(name)["opened"], UNREADABLE)  # it was opened under the rules as they were
    put(clients["ssm"], places(name)["rules"], UNREADABLE)
    if state == "on":
        rules_are_on(clients, name, key)
    elif attached(clients["organizations"], key["account"], key["rules"]):
        raise No("a rule is still on the account")
    at = written(now())
    put(clients["ssm"], places(name)["rules"], json.dumps({
        "v": 1, "environment": ENVIRONMENT[name], "account": key["account"], "key": key["arn"], "rules": state, "since": at if state == "on" else None, "written_at": at}))
    return f"said: the rules are {state}" + (f" since {at}. Every program has to be accepted anew" if state == "on" else ". Only a trial with made-up households can be handed out")


def openings(cloudtrail, name, key, since):
    """When the restore's role opened something with this key, by AWS's own records."""
    more = {}
    while True:
        page = cloudtrail.lookup_events(LookupAttributes=[{"AttributeKey": "EventName", "AttributeValue": "Decrypt"}], StartTime=since, **more)
        for event in page["Events"]:
            record = json.loads(event["CloudTrailEvent"])
            session = (record.get("userIdentity") or {}).get("sessionContext") or {}
            issuer = session.get("sessionIssuer") or {}
            if record.get("errorCode") is None and key["arn"] in [r.get("ARN") for r in record.get("resources") or []] and \
                    issuer.get("arn") == f"arn:aws:iam::{key['account']}:role/{name}-key-copies-restore" and str(session.get("sourceIdentity") or "").startswith("approval-"):
                yield datetime.fromisoformat(record["eventTime"].replace("Z", "+00:00"))
        if not page.get("NextToken"):
            return
        more = {"NextToken": page["NextToken"]}


def say_opened(clients, name, key, where, now):
    put(clients["ssm"], places(name)["opened"], UNREADABLE)
    settings = {"RULES": places(name)["rules"], "ENVIRONMENT": ENVIRONMENT[name], "ACCOUNT": key["account"], "KEY": key["arn"]}
    state, wrong = look.statement(clients["ssm"], settings, now().timestamp())
    if wrong or state != "on":
        raise No("; ".join(wrong) or "the rules are off")
    rules_are_on(clients, name, key)
    since = json.loads(clients["ssm"].get_parameter(Name=places(name)["rules"])["Parameter"]["Value"])["since"]
    began = datetime.fromisoformat(since.replace("Z", "+00:00"))
    opened = max((at for at in openings(clients["cloudtrail"], name, key, began) if began < at <= now()), default=None)
    if opened is None:
        raise No(f"AWS has no record of a copy opened with this key since {since}. A record can take 15 minutes to appear")
    put(clients["ssm"], places(name)["opened"], json.dumps({
        "v": 1, "environment": ENVIRONMENT[name], "account": key["account"], "key": key["arn"], "opened": written(opened), "opened_in": f"ejc3/aws{where}",
        "rules_since": since, "written_at": written(now())}))
    return f"said: a copy was opened under the rules on {written(opened)}"


def real(key):
    import boto3

    # the management account's own role sees the rules; everything else is looked at in the account that holds the copies
    session = boto3.client("sts").assume_role(RoleArn=key["admin_role"], RoleSessionName="family-recovery-key-say")["Credentials"]
    there = dict(region_name=REGION, aws_access_key_id=session["AccessKeyId"], aws_secret_access_key=session["SecretAccessKey"], aws_session_token=session["SessionToken"])
    return {"organizations": boto3.client("organizations"), **{one: boto3.client(one, **there) for one in ("cloudtrail", "iam", "kms", "lambda", "logs", "ssm")}}


def main(arguments, text, connect=real, now=lambda: datetime.now(timezone.utc)):
    fits = len(arguments) == 3 and arguments[0] in ENVIRONMENT and (
        arguments[1] == "rules" and arguments[2] in ("on", "off") or arguments[1] == "opened" and re.fullmatch(r"#\d{4,}", arguments[2]))
    try:
        key = json.loads(text)["stage" if arguments[0] == "family-stage" else "production"] if fits else None
        whole = bool(key and all(key[part] for part in ("account", "admin_role", "arn", "code"))) and len(key["rules"]) == 2
    except (ValueError, KeyError, TypeError):
        whole = False
    if not whole:
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    name, what, how = arguments
    try:
        print((say_rules if what == "rules" else say_opened)(connect(key), name, key, how, now))
    except Exception as error:
        print(f"NOT SAID: {error}. Until this has run to its end, nothing is handed out and nobody but listed accounts can sign in.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], sys.stdin.read()))
