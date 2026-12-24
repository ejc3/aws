#!/usr/bin/env python3
"""After Family's recovery key is made, and each time its two rules go back on: is anything there that was put in while they were off?

The rules keep the three functions and their roles as they are, and Terraform doesn't see what is added beside them: a second function
with the same role, other code in a function itself, a permission for another account to call it, a version, an alias, a web address, a place where its answers go, or a
queue in front of it. Nor another policy, trust or longer session on one of the roles, or a grant on the key. This looks for each and changes nothing. README, "Family recovery key", says when to run it.

  python3 scripts/family-recovery-key-check.py family-stage "$(terraform output -json family_recovery_key | jq -c .stage)"

on an administration machine, with credentials for the role this repository applies with in the copies' account. The second argument has the
key's ARN, the digests of the reviewed code by function, and each role as reviewed.
Ends with 0 only if it could look at everything and found nothing.
"""
import json
import re
import sys

REGION = "us-west-1"
FUNCTIONS = ("approver", "check", "handout")
ROLES = ("key-copies-restore", "recovery-approver", "recovery-check", "recovery-handout", "recovery-key-end", "recovery-operator", "recovery-practice")
# What each function is told (modules/family-recovery-key/main.tf). The values that name something in here are compared.
SETTINGS = {
    "approver": {"APPROVALS", "CLUSTER", "ENVIRONMENT", "PROGRAMS", "TOPIC"},
    "check": {"ACCOUNT", "APPROVALS", "ENVIRONMENT", "EXPECTED", "KEPT_DAYS", "KEY", "LOG_GROUP", "READY", "RULES", "USES"},
    "handout": {"APPROVALS", "CLUSTER", "ENVIRONMENT", "KEPT_DAYS", "KEY", "LOG_GROUP", "PLACE", "PRACTICE_ROLE", "PROGRAMS", "RESTORE_ROLE", "RULES", "TOPIC", "USES"},
}


# What AWS says of every function and what decides nothing here.
PLAIN = {"Architectures", "CodeSha256", "CodeSize", "ConfigSha256", "Description", "Environment", "EphemeralStorage", "FunctionArn", "FunctionName",
         "Handler", "LastModified", "LastUpdateStatus", "LastUpdateStatusReason", "LastUpdateStatusReasonCode", "Layers", "LoggingConfig", "MemorySize",
         "PackageType", "ResponseMetadata", "RevisionId", "Role", "Runtime", "RuntimeVersionConfig", "SnapStart", "State", "StateReason",
         "StateReasonCode", "Timeout", "TracingConfig", "Version", "VpcConfig"}
# What the reviewed function doesn't have.
NOT_OURS = {"AcceleratorConfig", "CapacityProviderConfig", "DeadLetterConfig", "DurableConfig", "FileSystemConfigs", "ImageConfigResponse", "KMSKeyArn",
            "MasterArn", "RuntimeConfig", "SigningJobArn", "SigningProfileVersionArn", "TenancyConfig"}


def pages(call, key, **asked):
    marker = {}
    while True:
        page = call(**asked, **marker)
        yield from page.get(key) or []
        if not page.get("NextMarker"):
            return
        marker = {"Marker": page["NextMarker"]}


def absent(call, **asked):
    """Whether AWS says that there is none. Any other error is no answer, and is raised."""
    try:
        call(**asked)
    except Exception as error:
        if getattr(error, "response", {}).get("Error", {}).get("Code") == "ResourceNotFoundException":
            return True
        raise
    return False


def same(variables, name, kind, account):
    """Whether a function is told what the reviewed one is. Who may ask, for what and from where is compared by the plan, which reads it too."""
    expected = {"ENVIRONMENT": {"family-stage": "stage", "family-prod": "production"}[name], "ACCOUNT": account,
                "APPROVALS": f"{name}-recovery-approvals", "USES": f"{name}-recovery-uses", "RULES": f"/family/{name}-recovery/rules", "READY": f"/family/{name}-recovery/ready",
                "RESTORE_ROLE": f"arn:aws:iam::{account}:role/{name}-key-copies-restore", "PRACTICE_ROLE": f"arn:aws:iam::{account}:role/{name}-recovery-practice", "LOG_GROUP": f"/aws/lambda/{name}-recovery-handout", "KEPT_DAYS": "365",
                "CLUSTER": f"arn:aws:ecs:{REGION}:{account}:cluster/{name}-restores", "TOPIC": f"arn:aws:sns:{REGION}:{account}:{name}-restore-uses"}
    return set(variables) == SETTINGS[kind] and all(variables[key] == value for key, value in expected.items() if key in variables)


def check_one(aws, name, kind, code):
    function, found = f"{name}-recovery-{kind}", []
    holders = [one["FunctionName"] for one in pages(aws.list_functions, "Functions", FunctionVersion="ALL") if one["Role"].endswith(f":role/{function}")]
    if function not in holders:
        raise RuntimeError(f"{function} isn't there with its own role")
    if len(holders) > 1:
        found.append(f"its role is on {len(holders)} functions or versions, and may be on one: {', '.join(sorted(holders))}")
    held = aws.get_function_configuration(FunctionName=function)
    account = held["Role"].split(":")[4]
    if kind == "check":  # its schedule, and nobody else
        policy = json.loads(aws.get_policy(FunctionName=function)["Policy"])["Statement"]
        if len(policy) != 1 or policy[0].get("Principal") != {"Service": "events.amazonaws.com"} or policy[0].get("Effect") != "Allow" or \
                policy[0].get("Condition") != {"ArnLike": {"AWS:SourceArn": f"arn:aws:events:{REGION}:{account}:rule/{function}"}}:
            found.append("somebody besides its schedule is allowed to call it")
    elif not absent(aws.get_policy, FunctionName=function):
        found.append("somebody outside the account, or a service, is allowed to call it")
    versions = [one["Version"] for one in pages(aws.list_versions_by_function, "Versions", FunctionName=function)]
    if versions != ["$LATEST"]:
        found.append(f"it has published versions: {', '.join(versions)}")
    for call, key, what in ((aws.list_aliases, "Aliases", "an alias"), (aws.list_function_url_configs, "FunctionUrlConfigs", "a web address"),
                            (aws.list_event_source_mappings, "EventSourceMappings", "a queue or stream in front of it")):
        if list(pages(call, key, FunctionName=function)):
            found.append(f"it has {what}")
    if not absent(aws.get_function_event_invoke_config, FunctionName=function):
        found.append("its answers may be sent somewhere")
    # Inactive is a function that nobody has called for weeks, and this one is called only for a restore.
    if held.get("State") not in ("Active", "Inactive") or held.get("LastUpdateStatus") != "Successful":
        raise RuntimeError(f"{function} is {held.get('State')}, its last change {held.get('LastUpdateStatus')}. If AWS is still at it, run this again in a "
                           "minute. If one says Failed, find out why first")
    if held["CodeSha256"] != code:
        found.append("its code is not the reviewed one")
    settings = {"Handler": f"{kind}.handler", "Runtime": "python3.13", "PackageType": "Zip"}
    odd = [key for key, value in settings.items() if held.get(key) != value]
    variables = (held.get("Environment") or {}).get("Variables") or {}
    if not same(variables, name, kind, account):
        odd.append("Environment")
    # The whole of it: a level could keep what the function writes out of its log.
    logging = held.get("LoggingConfig") or {}
    if logging.get("LogFormat") != "Text" or logging.get("LogGroup") != f"/aws/lambda/{function}" or \
            logging.get("ApplicationLogLevel") or logging.get("SystemLogLevel"):
        odd.append("LoggingConfig")
    if (held.get("VpcConfig") or {}).get("VpcId"):
        odd.append("VpcConfig")
    odd += sorted(key for key in NOT_OURS if held.get(key))
    if odd:
        found.append(f"its settings are not the reviewed ones: {', '.join(odd)}")
    if held.get("Layers"):
        found.append("other code runs beside it (a layer)")
    unknown = sorted(key for key, value in held.items() if value and key not in PLAIN | NOT_OURS)
    unknown += sorted(f"LoggingConfig.{key}" for key, value in logging.items()
                      if value and key not in ("ApplicationLogLevel", "LogFormat", "LogGroup", "SystemLogLevel"))
    if unknown and not found:  # nobody put these in: AWS says more than it did when this was written
        raise RuntimeError(f"AWS says something of {function} that this check doesn't know: {', '.join(unknown)}. Read what it means, and add it here in review")
    return found


def check(aws, name, key):
    """key: what Terraform's output says of it."""
    found = [f"{kind}: {one}" for kind in FUNCTIONS for one in check_one(aws["lambda"], name, kind, key["code"][kind])]
    for role in (f"{name}-{end}" for end in ROLES):
        own, attached = aws["iam"].list_role_policies(RoleName=role), aws["iam"].list_attached_role_policies(RoleName=role)
        if own["PolicyNames"] != ["all-it-may"] or attached["AttachedPolicies"] or own.get("IsTruncated") or attached.get("IsTruncated"):
            found.append(f"{role}: has another policy than its own")
            continue
        held, reviewed_ = aws["iam"].get_role(RoleName=role)["Role"], key["roles"][role]
        if held["AssumeRolePolicyDocument"] != json.loads(reviewed_["trust"]):
            found.append(f"{role}: may be taken by others than reviewed")
        if aws["iam"].get_role_policy(RoleName=role, PolicyName="all-it-may")["PolicyDocument"] != json.loads(reviewed_["policy"]):
            found.append(f"{role}: may do something else than reviewed")
        # A longer one is a sign that somebody took a session while the rules were off, which could still be going.
        if held["MaxSessionDuration"] != 3600 or held.get("PermissionsBoundary"):
            found.append(f"{role}: its sessions may be longer than an hour, or it has a boundary")
    # The hand-out knows a task by its role's session, which is named after it. Whoever else could take that role could name one like a task.
    trust = aws["iam"].get_role(RoleName=key["runner"])["Role"]["AssumeRolePolicyDocument"]["Statement"]
    account = key["arn"].split(":")[4]
    if not trust or any(s.get("Effect") != "Allow" or s.get("Principal") != {"Service": "ecs-tasks.amazonaws.com"} or s.get("Action") != "sts:AssumeRole" or
                        (s.get("Condition") or {}).get("StringEquals", {}).get("aws:SourceAccount") != account for s in trust):
        found.append(f"{key['runner']}: may be taken by others than the container service")
    # a grant lets somebody use the key past its policy
    if aws["kms"].list_grants(KeyId=key["arn"])["Grants"]:
        found.append("the key: is lent to somebody by a grant")
    return found


def reviewed(text, name):
    """What Terraform says of the key, or None if that isn't what it is."""
    try:
        given = json.loads(text)
        key, codes = given["arn"], given["code"]
        good = re.fullmatch(rf"{name}-restore[a-z-]*", given["runner"]) and sorted(given["roles"]) == sorted(f"{name}-{role}" for role in ROLES) and sorted(codes) == sorted(FUNCTIONS) and all(re.fullmatch(r"[A-Za-z0-9+/]{43}=", codes[f]) for f in FUNCTIONS) and re.fullmatch(rf"arn:aws:kms:{REGION}:\d{{12}}:key/[0-9a-z-]+", key)
    except (ValueError, KeyError, TypeError):
        return None
    return given if good else None


def main(arguments, client=None):
    given = reviewed(arguments[1], arguments[0]) if len(arguments) == 2 and re.fullmatch(r"family-(stage|prod)", arguments[0]) else None
    if given is None:
        print("usage: family-recovery-key-check.py family-stage|family-prod '<terraform's output for it, as JSON>'", file=sys.stderr)
        return 2
    if client is None:
        import boto3
        client = {name: boto3.client(name, region_name=REGION) for name in ("lambda", "iam", "kms")}
    try:
        found = check(client, arguments[0], given)
    except Exception as error:
        print(f"NOT CHECKED: {error}. Don't rely on the rules until this has run.", file=sys.stderr)
        return 1
    for line in found:
        print(f"FOUND: {line}")
    print("Take the rules off, remove it, put them on and check again." if found else "The three functions are the reviewed ones, and nothing was put in beside them.")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
