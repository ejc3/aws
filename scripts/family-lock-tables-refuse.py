#!/usr/bin/env python3
"""Asks AWS for real whether the tables with the locks on Family's keys refuse to be copied, put back to an earlier state, exported or filled from elsewhere.

A deleted household stays deleted because nobody can do any of that (modules/family-key-locks, its guard). The role that administers the account tries each way
once, in both Regions, and each has to be refused with AccessDenied. On the jumpbox, once the tables are there and after each change of their rules:

  python3 scripts/family-lock-tables-refuse.py family-stage <the role that this repository applies with in that account>

Each try is made so that nothing is harmed if it isn't refused: no lock is read or written, a restore's target is always a new name, and what comes of a try is taken
away again at once. Only the import names the table itself, and AWS never fills one that exists. A way that isn't refused, or an answer that isn't clear, is said, and the script ends with an error.
"""

import re
import sys

REGIONS = ("us-west-1", "us-west-2")
BACKUP = "01234567890123-0a1b2c3d"  # of a backup that doesn't exist: AWS asks for the right before it looks for it


def refused(error):
    return getattr(error, "response", {}).get("Error", {}).get("Code") in ("AccessDenied", "AccessDeniedException")


def ways(table, arn):
    """[(what is tried, the call, what it's given, how to take back what came of it)]. The target of a restore is always a new name."""
    new, nowhere = f"{table}-refusal-try", f"{table}-refusal-try-no-such-bucket"
    drop = [("delete_table", lambda _answer: {"TableName": new})]
    return [
        ("keep its history, to put it back later", "update_continuous_backups", {"TableName": table, "PointInTimeRecoverySpecification": {"PointInTimeRecoveryEnabled": True}},
         [("update_continuous_backups", lambda _answer: {"TableName": table, "PointInTimeRecoverySpecification": {"PointInTimeRecoveryEnabled": False}})]),
        ("make a backup of it", "create_backup", {"TableName": table, "BackupName": "refusal-try"}, [("delete_backup", lambda answer: {"BackupArn": answer["BackupDetails"]["BackupArn"]})]),
        ("make a table of its earlier state", "restore_table_to_point_in_time", {"SourceTableName": table, "TargetTableName": new, "UseLatestRestorableTime": True}, drop),
        ("make a table of a backup of it", "restore_table_from_backup", {"TargetTableName": new, "BackupArn": f"{arn}/backup/{BACKUP}"}, drop),
        ("export it", "export_table_to_point_in_time", {"TableArn": arn, "S3Bucket": nowhere}, []),
        # The one try that names the table as what is filled. It's there, so without the refusal AWS would say that it exists already.
        ("fill it from a file", "import_table", {"S3BucketSource": {"S3Bucket": nowhere}, "InputFormat": "DYNAMODB_JSON", "TableCreationParameters": {
            "TableName": table, "AttributeDefinitions": [{"AttributeName": "id", "AttributeType": "S"}], "KeySchema": [{"AttributeName": "id", "KeyType": "HASH"}], "BillingMode": "PAY_PER_REQUEST"}}, []),
    ]


def look(client, table, account, say=print):
    """How many ways weren't refused, over both Regions."""
    wrong = 0
    for region in REGIONS:
        dynamodb, arn = client("dynamodb", region), f"arn:aws:dynamodb:{region}:{account}:table/{table}"
        dynamodb.describe_table(TableName=table)  # it has to be there: a refusal for want of a table proves nothing
        for what, call, given, undo in ways(table, arn):
            try:
                answer = getattr(dynamodb, call)(**given)
            except Exception as error:
                if refused(error):
                    say(f"refused      {region}  {what}")
                    continue
                wrong += 1
                say(f"NOT REFUSED  {region}  {what}: AWS answered {type(error).__name__}, and nothing came of it")
                continue
            wrong += 1
            say(f"NOT REFUSED  {region}  {what}: IT WENT THROUGH")
            for back, of in undo:
                try:
                    getattr(dynamodb, back)(**of(answer))
                    say(f"             {region}  taken back ({back})")
                except Exception as error:
                    say(f"             {region}  NOT TAKEN BACK ({back}: {type(error).__name__}). Do it by hand now.")
    return wrong


def main(arguments):
    if len(arguments) != 2 or not re.fullmatch(r"family-(stage|prod)|costume-stage", arguments[0]) or not re.fullmatch(r"arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]+", arguments[1]):
        print("usage: family-lock-tables-refuse.py <family-stage, family-prod or costume-stage> <the administering role's ARN>", file=sys.stderr)
        return 2
    import boto3
    taken = boto3.client("sts").assume_role(RoleArn=arguments[1], RoleSessionName="family-lock-tables-refuse")["Credentials"]
    keys = {"aws_access_key_id": taken["AccessKeyId"], "aws_secret_access_key": taken["SecretAccessKey"], "aws_session_token": taken["SessionToken"]}
    try:
        wrong = look(lambda name, region: boto3.client(name, region_name=region, **keys), f"{arguments[0]}-key-locks", arguments[1].split(":")[4])
    except Exception as error:
        print(f"NOT TRIED: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    print(f"{wrong} ways are open. Tell Family's coordinator at once." if wrong else "Every way is refused in both Regions.")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
