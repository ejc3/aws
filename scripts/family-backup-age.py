"""family-backup-age: how old is the newest moment Family's database can be restored to? (family-staging-alerts.tf)

Runs every five minutes in the app's own account. It asks RDS for the instance's LatestRestorableTime, which log archiving
moves forward about every five minutes, and writes its age in minutes as the metric BackupAgeMinutes (CloudWatch's
embedded metric format). A run that fails, or an instance that has no such time, writes nothing: the alarm counts that as
stale.
"""

import datetime
import json
import os
import time


def line(instance, described, now):
    """The run's line of log: the age of the newest restorable moment."""
    latest = described["DBInstances"][0]["LatestRestorableTime"]
    age = (now - latest).total_seconds() / 60
    return json.dumps({
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [{
                "Namespace": "FamilyBackup",
                "Dimensions": [["Instance"]],
                "Metrics": [{"Name": "BackupAgeMinutes"}],
            }],
        },
        "Instance": instance,
        "BackupAgeMinutes": round(age, 1),
    })


def handler(event, context=None):
    import boto3

    instance = os.environ["INSTANCE"]
    described = boto3.client("rds").describe_db_instances(DBInstanceIdentifier=instance)
    print(line(instance, described, datetime.datetime.now(datetime.timezone.utc)))
