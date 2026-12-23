#!/usr/bin/env python3
"""After Family's recovery key is made, and each time its two rules go back on: is anything there that was put in while they were off?

The rules keep the approval function and its role as they are, and Terraform doesn't see what is added beside them: a second function
with the same role, a permission for another account to call it, a version, an alias, a web address, a place where its answers go, or a
queue in front of it. This looks for each and changes nothing. README, "Family recovery key", says when to run it.

  python3 scripts/family-recovery-key-check.py family-stage        on an administration machine, with AWS_PROFILE or credentials for the
                                                                  role this repository applies with in the copies' account
Ends with 0 only if it could look at everything and found nothing.
"""
import re
import sys

REGION = "us-west-1"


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


def check(aws, name):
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
    if held.get("Layers"):
        found.append("other code runs beside it (a layer)")
    return found


def main(arguments, client=None):
    if len(arguments) != 1 or not re.fullmatch(r"family-(stage|prod)", arguments[0]):
        print("usage: family-recovery-key-check.py family-stage|family-prod", file=sys.stderr)
        return 2
    if client is None:
        import boto3
        client = boto3.client("lambda", region_name=REGION)
    try:
        found = check(client, arguments[0])
    except Exception as error:
        print(f"NOT CHECKED: {error}. Don't rely on the rules until this has run.", file=sys.stderr)
        return 1
    for line in found:
        print(f"FOUND: {line}")
    print("Take the rules off, remove it, put them on and check again." if found else "Nothing was put in beside the approval function.")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
