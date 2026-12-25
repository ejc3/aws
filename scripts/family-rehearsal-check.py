#!/usr/bin/env python3
"""Asks AWS's own simulator whether a role of the rehearsal reaches anything else in Family's staging account (family-rehearsal.tf).
On the jumpbox, after the apply and before the directory's first deploy. It reads, and changes nothing:

  python3 scripts/family-rehearsal-check.py "$(terraform output -raw family_rehearsal_admin_role)"

It takes every key, table and bucket that the account has, not a list from here, and every role to become. First each role has to be
let do its own work: a simulator that refuses everything would prove nothing. The other direction, that nobody else reaches the
rehearsal's things, is in those things' own policies; the simulator can't try such a policy for a role, so that is the offline test's.
"""

import sys

REGIONS = ("us-west-1", "us-west-2")
OURS = "family-stage-rehearsal-"
CONTEXT = [
    {"ContextKeyName": "kms:EncryptionContext:dolphin-identity", "ContextKeyValues": ["root/7/group/g1"], "ContextKeyType": "string"},
    {"ContextKeyName": "kms:EncryptionContextKeys", "ContextKeyValues": ["dolphin-identity"], "ContextKeyType": "stringList"},
    {"ContextKeyName": "kms:MacAlgorithm", "ContextKeyValues": ["HMAC_SHA_256"], "ContextKeyType": "string"},
    {"ContextKeyName": "s3:if-none-match", "ContextKeyValues": ["*"], "ContextKeyType": "string"},
]
TRIED = {
    "key": ["kms:Decrypt", "kms:Encrypt", "kms:GenerateMac", "kms:GenerateDataKey", "kms:CreateGrant", "kms:PutKeyPolicy", "kms:ScheduleKeyDeletion"],
    "table": ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem", "dynamodb:Scan", "dynamodb:DeleteTable", "dynamodb:PutResourcePolicy"],
    "bucket": ["s3:ListBucket", "s3:ListBucketVersions", "s3:PutBucketPolicy", "s3:DeleteBucket"],
    "object": ["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject", "s3:DeleteObject", "s3:DeleteObjectVersion"],
    "role": ["sts:AssumeRole", "iam:PassRole", "iam:PutRolePolicy", "iam:UpdateAssumeRolePolicy"],
}


def every(client, call, field, **more):
    return [one for page in client.get_paginator(call).paginate(**more) for one in page[field]]


def things(aws):
    """[(kind, ARN, whether it is the rehearsal's)], of the whole account."""
    found = []
    for region in REGIONS:
        for name in every(aws("dynamodb", region), "list_tables", "TableNames"):
            found.append(("table", aws("dynamodb", region).describe_table(TableName=name)["Table"]["TableArn"], name.startswith(OURS)))
    names = {}
    for alias in every(aws("kms", REGIONS[0]), "list_aliases", "Aliases"):
        names.setdefault(alias.get("TargetKeyId"), []).append(alias["AliasName"])
    for key in every(aws("kms", REGIONS[0]), "list_keys", "Keys"):
        found.append(("key", key["KeyArn"], any(name.startswith(f"alias/{OURS}") for name in names.get(key["KeyId"], []))))
    for bucket in aws("s3", REGIONS[0]).list_buckets()["Buckets"]:
        arn, ours = f"arn:aws:s3:::{bucket['Name']}", bucket["Name"].startswith(OURS)
        found += [("bucket", arn, ours), ("object", f"{arn}/copies/x", ours), ("object", f"{arn}/x", ours)]
    for role in every(aws("iam", REGIONS[0]), "list_roles", "Roles"):
        found.append(("role", role["Arn"], role["RoleName"].startswith(OURS)))
    return found


def allowed(iam, role, actions, resource):
    results = every(iam, "simulate_principal_policy", "EvaluationResults", PolicySourceArn=role, ActionNames=actions, ResourceArns=[resource], ContextEntries=CONTEXT)
    if {one["EvalActionName"] for one in results} != set(actions):
        raise RuntimeError(f"the simulator didn't answer for every action on {resource}")
    return {one["EvalActionName"] for one in results if one["EvalDecision"] == "allowed"}


def check(aws):
    """What is not as it has to be. Empty: the rehearsal's roles reach their own things and nothing else."""
    found, iam = things(aws), aws("iam", REGIONS[0])
    roles = {arn.rsplit("/", 1)[1].removeprefix(OURS): arn for kind, arn, ours in found if kind == "role" and ours}
    if set(roles) != {"key-broker", "key-locks", "copier"}:
        return [f"the rehearsal's roles are {sorted(roles)}, and not the three"]
    for kind, least in (("table", 2), ("key", 1), ("bucket", 1), ("role", 1)):
        if sum(1 for one, _, ours in found if one == kind and not ours) < least:
            return [f"staging's own {kind}s weren't found, so nothing was tried on them"]
    may, wrong = {role: set() for role in roles}, []
    for role, arn in roles.items():
        for kind, resource, ours in found:
            can = allowed(iam, arn, TRIED[kind], resource)
            if ours:
                may[role] |= can
            elif can:
                wrong.append(f"{role} may {', '.join(sorted(can))} on {resource}")
    for role, own in (("key-broker", {"kms:Decrypt", "kms:Encrypt", "kms:GenerateMac"}), ("key-locks", {"dynamodb:GetItem", "dynamodb:PutItem"}), ("copier", {"s3:PutObject"})):
        if may[role] != own:
            wrong.append(f"{role} may {sorted(may[role])} on the rehearsal's own things, and not {sorted(own)}")
    return wrong


def main(arguments):
    if len(arguments) != 1 or not arguments[0].startswith("arn:aws:iam::"):
        print('usage: family-rehearsal-check.py "$(terraform output -raw family_rehearsal_admin_role)"', file=sys.stderr)
        return 2
    import boto3
    taken = boto3.client("sts").assume_role(RoleArn=arguments[0], RoleSessionName="family-rehearsal-check")["Credentials"]
    keys = {"aws_access_key_id": taken["AccessKeyId"], "aws_secret_access_key": taken["SecretAccessKey"], "aws_session_token": taken["SessionToken"]}
    made = {}
    try:
        wrong = check(lambda name, region: made.setdefault((name, region), boto3.client(name, region_name=region, **keys)))
    except Exception as error:
        print(f"NOT CHECKED: {error}. The directory waits until this has run.", file=sys.stderr)
        return 1
    for line in wrong:
        print(f"FOUND: {line}")
    print("The directory waits." if wrong else "The rehearsal's three roles do their own work, and reach nothing else in the account.")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
