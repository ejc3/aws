#!/usr/bin/env python3
"""Asks AWS's own simulator whether a role of the rehearsal reaches anything else in Family's staging account (family-rehearsal.tf).
On the jumpbox, after the apply and before the directory's first deploy. It reads, and changes nothing:

  python3 scripts/family-rehearsal-check.py "$(terraform output -raw family_rehearsal_admin_role)"

It takes every key, table and bucket that the account has, not a list from here, and every role to become. First each role has to be
let do its own work: a simulator that refuses everything would prove nothing.

The other direction, that nobody else reaches the rehearsal's things, is in those things' own policies, which the simulator can't try for
a role. So it is asked for real, by the role this looks with, which may do everything in the account: an item that doesn't exist in each
table, and a use of each key as a dry run, which does nothing even if it's let through. Each has to be refused. The store lets that role in,
to end it one day, so there the offline test is all there is; and a dry run of an opening needs something sealed, so sealing stands for both.

A second look goes before the directory's first deploy too, while no lock is in the tables. On the owner's own machine, which may take the reading role:

  python3 scripts/family-rehearsal-check.py "arn:aws:iam::<Family's staging account>:role/family-stage-read"

Both tables have to refuse that role a whole row and the lock, and answer when it asks only whether a row is there. It asks for a row that doesn't exist.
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
    "else": ["secretsmanager:GetSecretValue", "ssm:GetParameter", "ses:SendEmail", "rds:CreateDBSnapshot", "lambda:InvokeFunction", "logs:GetLogEvents", "cloudwatch:PutMetricData"],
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
        try:
            aliases, keys = (every(aws("kms", region), call, field) for call, field in (("list_aliases", "Aliases"), ("list_keys", "Keys")))
        except Exception as error:
            if region == REGIONS[0] or not refused(error):
                raise
            continue  # the account's rule on Regions allows no key there, not even a look
        names = {}
        for alias in aliases:
            names.setdefault(alias.get("TargetKeyId"), []).append(alias["AliasName"])
        for key in keys:
            its = [name.removeprefix(f"alias/{OURS}") for name in names.get(key["KeyId"], []) if name.startswith(f"alias/{OURS}")]
            found.append((f"key {its[0]}" if its else "key", key["KeyArn"], bool(its)))
    for bucket in aws("s3", REGIONS[0]).list_buckets()["Buckets"]:
        arn, ours = f"arn:aws:s3:::{bucket['Name']}", bucket["Name"].startswith(f"{OURS}copies-")  # not the records of a try: none of the three roles has a right there
        found += [("bucket", arn, ours), ("object", f"{arn}/copies/x", ours), ("object", f"{arn}/x", ours)]
    for role in every(aws("iam", REGIONS[0]), "list_roles", "Roles"):
        found.append(("role", role["Arn"], role["RoleName"].startswith(OURS)))
    return [*found, ("else", "*", False)]


def refused(error):
    return getattr(error, "response", {}).get("Error", {}).get("Code") in ("AccessDenied", "AccessDeniedException")


def asked_for_real(aws, found):
    """The rehearsal's own things that let in the role this looks with."""
    calls = []
    for kind, arn, ours in found:
        region = arn.split(":")[3] if kind == "table" or kind.startswith("key") else None
        if ours and kind == "table":
            calls.append((arn, lambda arn=arn, region=region: aws("dynamodb", region).get_item(TableName=arn.rsplit("/", 1)[1], Key={"id": {"S": "there is none"}})))
        elif ours and kind == "key find":
            calls.append((arn, lambda arn=arn, region=region: aws("kms", region).generate_mac(KeyId=arn, Message=b"x", MacAlgorithm="HMAC_SHA_256", DryRun=True)))
        elif ours and kind in ("key wrap", "key seal"):
            how = {"EncryptionAlgorithm": "RSAES_OAEP_SHA_256"} if kind == "key seal" else {"EncryptionContext": {"dolphin-identity": "root/7/group/g1"}}
            calls.append((arn, lambda arn=arn, region=region, how=how: aws("kms", region).encrypt(KeyId=arn, Plaintext=b"x", DryRun=True, **how)))
    if len(calls) != 5:
        return [f"{len(calls)} of the rehearsal's two tables and three keys were found to try"]
    wrong = []
    for arn, call in calls:
        try:
            call()
            wrong.append(f"{arn} lets in a role that isn't the directory's")
        except Exception as error:
            if not refused(error):  # a dry run that would have worked says so as an error too
                wrong.append(f"{arn} didn't refuse a role that isn't the directory's: {type(error).__name__}")
    return wrong


def allowed(iam, role, actions, resource):
    results = every(iam, "simulate_principal_policy", "EvaluationResults", PolicySourceArn=role, ActionNames=actions, ResourceArns=[resource], ContextEntries=CONTEXT)
    if {one["EvalActionName"] for one in results} != set(actions):
        raise RuntimeError(f"the simulator didn't answer for every action on {resource}")
    return {one["EvalActionName"] for one in results if one["EvalDecision"] == "allowed"}


def check(aws):
    """What is not as it has to be. Empty: the rehearsal's roles reach their own things and nothing else."""
    found, iam = things(aws), aws("iam", REGIONS[0])
    roles = {arn.rsplit("/", 1)[1].removeprefix(OURS): arn for kind, arn, ours in found if kind == "role" and ours}
    # A fourth would be more than a surplus: the directory's settings name family-stage-rehearsal-no-mail as the role that sends its mail, and none goes out because there is none.
    if set(roles) != {"key-broker", "key-locks", "copier"}:
        return [f"the rehearsal's roles are {sorted(roles)}, and not the three"]
    for kind, least in (("table", 2), ("key", 1), ("bucket", 1), ("role", 1)):
        if sum(1 for one, _, ours in found if one == kind and not ours) < least:
            return [f"staging's own {kind}s weren't found, so nothing was tried on them"]
    may, wrong = {role: set() for role in roles}, []
    for role, arn in roles.items():
        for kind, resource, ours in found:
            can = allowed(iam, arn, TRIED[kind.split()[0]], resource)
            if ours:
                may[role] |= can
            elif can:
                wrong.append(f"{role} may {', '.join(sorted(can))} on {resource}")
    for role, own in (("key-broker", {"kms:Decrypt", "kms:Encrypt", "kms:GenerateMac"}), ("key-locks", {"dynamodb:GetItem", "dynamodb:PutItem"}), ("copier", {"s3:PutObject"})):
        if may[role] != own:
            wrong.append(f"{role} may {sorted(may[role])} on the rehearsal's own things, and not {sorted(own)}")
    return wrong + asked_for_real(aws, found)


READER = ":role/family-stage-read"
ASKED = {"a whole row": None, "the lock": ["lock"], "the lock beside the id": ["id", "lock"], "whether a row is there and was wiped": ["id", "wipedAt"]}


def check_reader(aws):
    """What the tables don't do as they have to for the reading role. AWS judges the right before it looks for the row, so a made-up one is enough."""
    wrong = []
    for region in REGIONS:
        for what, names in ASKED.items():
            # by a stand-in: "lock" is a word of DynamoDB's own, and the request would be refused for that
            named = {} if names is None else {"ProjectionExpression": ", ".join(f"#{name}" for name in names), "ExpressionAttributeNames": {f"#{name}": name for name in names}}
            try:
                aws("dynamodb", region).get_item(TableName=f"{OURS}key-locks", Key={"id": {"S": "there is none"}}, **named)
                answer = "answered"
            except Exception as error:
                answer = "refused" if refused(error) else type(error).__name__
            if answer != ("answered" if names == ["id", "wipedAt"] else "refused"):
                wrong.append(f"{region}, asked for {what}: {answer}")
    return wrong


def main(arguments):
    if len(arguments) != 1 or not arguments[0].startswith("arn:aws:iam::"):
        print('usage: family-rehearsal-check.py "$(terraform output -raw family_rehearsal_admin_role)"', file=sys.stderr)
        return 2
    import boto3
    taken = boto3.client("sts").assume_role(RoleArn=arguments[0], RoleSessionName="family-rehearsal-check")["Credentials"]
    keys = {"aws_access_key_id": taken["AccessKeyId"], "aws_secret_access_key": taken["SecretAccessKey"], "aws_session_token": taken["SessionToken"]}
    made, reader = {}, arguments[0].endswith(READER)
    try:
        wrong = (check_reader if reader else check)(lambda name, region: made.setdefault((name, region), boto3.client(name, region_name=region, **keys)))
    except Exception as error:
        print(f"NOT CHECKED: {error}. The directory waits until this has run.", file=sys.stderr)
        return 1
    for line in wrong:
        print(f"FOUND: {line}")
    if reader:
        print("The directory waits, and the reading role's exception goes out of the tables' policy." if wrong else "Both tables refuse the reading role a whole row and the lock, and tell it whether a row is there.")
        return 1 if wrong else 0
    print("The directory waits." if wrong else "The rehearsal's three roles do their own work and reach nothing else in the account, and its keys and tables refuse even the role that may do everything there.")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
