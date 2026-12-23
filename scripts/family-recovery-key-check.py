#!/usr/bin/env python3
"""After Family's recovery key is made, and each time its two rules go back on: is anything there that was put in while they were off?

The rules keep the approval function and its role as they are, and Terraform doesn't see what is added beside them: a second function
with the same role, other code in the function itself, a permission for another account to call it, a version, an alias, a web address, a place where its answers go, or a
queue in front of it. This looks for each and changes nothing. README, "Family recovery key", says when to run it.

  python3 scripts/family-recovery-key-check.py family-stage "$(terraform output -json family_recovery_key | jq -r .stage.approver_code)"

on an administration machine, with credentials for the role this repository applies with in the copies' account. The second argument is the
digest of the reviewed code.
Ends with 0 only if it could look at everything and found nothing.
"""
import re
import sys

REGION = "us-west-1"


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


def check(aws, name, code):
    function, found = f"{name}-recovery-approver", []
    holders = [one["FunctionName"] for one in pages(aws.list_functions, "Functions", FunctionVersion="ALL") if one["Role"].endswith(f":role/{function}")]
    if function not in holders:
        raise RuntimeError(f"{function} isn't there with its own role")
    if len(holders) > 1:
        found.append(f"its role is on {len(holders)} functions or versions, and may be on one: {', '.join(sorted(holders))}")
    if not absent(aws.get_policy, FunctionName=function):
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
    held = aws.get_function_configuration(FunctionName=function)
    # Inactive is a function that nobody has called for weeks, and this one is called only for a restore.
    if held.get("State") not in ("Active", "Inactive") or held.get("LastUpdateStatus") != "Successful":
        raise RuntimeError(f"{function} is {held.get('State')}, its last change {held.get('LastUpdateStatus')}. If AWS is still at it, run this again in a "
                           "minute. If one says Failed, find out why first")
    if held["CodeSha256"] != code:
        found.append("its code is not the reviewed one")
    settings = {"Handler": "approver.handler", "Runtime": "python3.13", "PackageType": "Zip"}
    odd = [key for key, value in settings.items() if held.get(key) != value]
    variables = (held.get("Environment") or {}).get("Variables") or {}
    if variables != {"TABLE": f"{name}-recovery-approvals", "RESTORE_ROLE": f"{held['Role'].rsplit('/', 1)[0]}/{name}-key-copies-restore"}:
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


def main(arguments, client=None):
    if len(arguments) != 2 or not re.fullmatch(r"family-(stage|prod)", arguments[0]) or not re.fullmatch(r"[A-Za-z0-9+/]{43}=", arguments[1]):
        print("usage: family-recovery-key-check.py family-stage|family-prod <digest of the reviewed code>", file=sys.stderr)
        return 2
    if client is None:
        import boto3
        client = boto3.client("lambda", region_name=REGION)
    try:
        found = check(client, *arguments)
    except Exception as error:
        print(f"NOT CHECKED: {error}. Don't rely on the rules until this has run.", file=sys.stderr)
        return 1
    for line in found:
        print(f"FOUND: {line}")
    print("Take the rules off, remove it, put them on and check again." if found else "The approval function is the reviewed one, and nothing was put in beside it.")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
