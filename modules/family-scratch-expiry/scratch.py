"""Delete a restore drill's test database a day after it was made, and say so if one is left.

A drill restores Family's database, with the names of people who have since deleted their accounts. The
drill deletes its copy itself; this is for the one it forgot. It deletes only what is named as scratch, is
not protected from deletion, is a day old, and was marked by this function twelve hours before, when an
alarm said so. A run that comes late marks first and deletes later. After a real disaster a restored database
IS production, under some other name or in the other Region, so anything else is reported and never touched.

RDS's automated backups are copies too, and may be kept when their database is deleted. No policy can forbid
that: RDS gives IAM nothing to check an instance's backup retention by. So where no production database lives,
this deletes what was kept of a scratch database as soon as it sees it. IAM cannot tell whose a backup is
either, so in the production account it has no permission to, and a person is told.
"""

from datetime import datetime, timedelta, timezone
import json
import os

SCRATCH = "family-scratch-"
LIFE = timedelta(days=1)
# Time for somebody who has begun to rely on one to turn on its deletion protection.
NOTICE = timedelta(hours=12)
MARK = "family-scratch-notice"
# Each notice is given again in the next hourly run. Two in one minute (a run that failed and was tried again) are one
# message to the alarm, so the second would go unheard.
AGAIN = timedelta(minutes=90)
# The most days that automated backups may be kept, production's too: a deleted person's rows are in them that much longer.
BACKUPS = 7
# How far back they may really go. RDS drops the oldest once a day.
OLDEST = timedelta(days=BACKUPS + 2)


def marked(db, now):
    """When this gave notice of this very database, or None. A restore can copy tags, and a time that cannot
    be is no notice either."""
    for tag in db.get("TagList", []):
        if tag["Key"] == MARK:
            when, _, whose = tag["Value"].partition(" ")
            try:
                at = datetime.fromisoformat(when)
            except ValueError:
                return None
            return at if whose == db["DbiResourceId"] and at.tzinfo and db["InstanceCreateTime"] <= at <= now else None
    return None


def too_long(name, days, say):
    """Whether automated backups go back too far, or nobody can tell."""
    if days in range(BACKUPS + 1):
        return False
    say(f"{name} keeps automated backups for {days} days, and {BACKUPS} is the most: a person puts it right")
    return True


def one(rds, db, known, now, say, notice):
    """What one database counts as: "left" or None. Raises if a call to end it fails."""
    name, made = db["DBInstanceIdentifier"], db.get("InstanceCreateTime")
    if name == known:
        return "left" if too_long(name, db.get("BackupRetentionPeriod"), say) else None
    if made is None and db.get("DBInstanceStatus") == "creating":
        return None
    if made is None or not name.startswith(SCRATCH) or db.get("DeletionProtection") is not False:
        if made is not None and name.startswith(SCRATCH) and db.get("DeletionProtection") is True and marked(db, now):
            # A notice given before somebody protected this database cannot authorize a later deletion.
            rds.add_tags_to_resource(ResourceName=db["DBInstanceArn"], Tags=[{"Key": MARK, "Value": "protected"}])
        if made is not None and now - made <= LIFE:
            return None
        say(f"{name} is not an unprotected scratch database with a date, nor the known one: a person decides")
        return "left"
    if db.get("BackupRetentionPeriod"):
        # each day of it is another copy, and one that can outlive the database
        say(f"{name} keeps automated backups: set them to 0 days")
        return expiring(rds, db, now, say, notice) or "left"
    return expiring(rds, db, now, say, notice)


def expiring(rds, db, now, say, notice):
    """What an unprotected scratch database counts as, by its age and its notice. `notice` says that one is given."""
    name, made = db["DBInstanceIdentifier"], db["InstanceCreateTime"]
    if now - made < LIFE - NOTICE:
        return None
    given = marked(db, now)
    if given is None:
        # Said first, and marked as said after: a run that ends between the two says it again.
        say(f"{name} will be deleted in {NOTICE}: turn on its deletion protection to keep it")
        notice()
        rds.add_tags_to_resource(ResourceName=db["DBInstanceArn"], Tags=[{"Key": MARK, "Value": f"{now.isoformat()} {db['DbiResourceId']}"}])
        return None
    if now - given <= AGAIN:
        notice()
    if now - given < NOTICE or now - made < LIFE:
        return None
    if db.get("DBInstanceStatus") != "deleting":
        rds.delete_db_instance(DBInstanceIdentifier=name, SkipFinalSnapshot=True, DeleteAutomatedBackups=True)
    return "left"


def kept(rds, backup, may_end, now, say):
    """What one automated backup counts as: "left" if it was kept after its database was deleted or goes back too far, or None."""
    of = backup["DBInstanceIdentifier"]
    if backup.get("Status") != "retained":
        # of a database that is there, or its copy in the other Region
        oldest = (backup.get("RestoreWindow") or {}).get("EarliestTime")
        if oldest and now - oldest > OLDEST:
            say(f"{of}'s automated copy goes back to {oldest}, further than {BACKUPS} days: a person puts it right")
            return "left"
        return "left" if too_long(f"{of}'s automated copy", backup.get("BackupRetentionPeriod"), say) else None
    if not (may_end and of.startswith(SCRATCH)):
        say(f"backups of {of} were kept after it was deleted: a person decides")
        return "left"
    if backup.get("DBInstanceAutomatedBackupsArn"):
        rds.delete_db_instance_automated_backup(DBInstanceAutomatedBackupsArn=backup["DBInstanceAutomatedBackupsArn"])
    else:
        rds.delete_db_instance_automated_backup(DbiResourceId=backup["DbiResourceId"])
    say(f"backups of {of} were kept after it was deleted, and are deleted now")
    return "left"  # until a run no longer finds them


def expire(regions, production, now, report, say=print, may_end_kept=False):
    """`regions`: (RDS client, Region). `production`: the one known database, by Region. `may_end_kept`: whether
    it may delete the backups that were kept of a scratch database.

    What is left is a number, for an alarm of its own. An error means that this could not do its work, so
    the alarm on errors stays able to say that while a database somebody has to decide about is still there.
    """
    failures = []
    for rds, region in regions:
        left = 0
        try:
            for page in rds.get_paginator("describe_db_instances").paginate():
                for db in page["DBInstances"]:
                    try:
                        what = one(rds, db, production.get(region), now, lambda text: say(f"{region}: {text}"),
                                   lambda: report(region, "DatabasesEnding", 1))
                    except Exception as error:
                        what = "left"
                        failures.append(f"{db['DBInstanceIdentifier']} in {region} was not ended ({type(error).__name__})")
                    left += what is not None
            seen = True
        except Exception as error:
            seen = False
            failures.append(f"{region} was not listed ({type(error).__name__})")
        try:
            # Backups that somebody chose to keep when they deleted the database they were of.
            for page in rds.get_paginator("describe_db_instance_automated_backups").paginate():
                for backup in page["DBInstanceAutomatedBackups"]:
                    try:
                        what = kept(rds, backup, may_end_kept, now, lambda text: say(f"{region}: {text}"))
                    except Exception as error:
                        what = "left"
                        failures.append(f"backups of {backup['DBInstanceIdentifier']} in {region} were not deleted ({type(error).__name__})")
                    left += what is not None
        except Exception as error:
            seen = False
            failures.append(f"backups in {region} were not listed ({type(error).__name__})")
        if seen or left:
            report(region, "DatabasesLeft", left)
        if seen:
            report(region, "Looked", 1)
    if failures:
        raise RuntimeError("; ".join(sorted(failures)))


def clients():
    import boto3

    return [(boto3.client("rds", region_name=region), region) for region in json.loads(os.environ["REGIONS"])]


def handler(event, context):
    now = datetime.now(timezone.utc)

    def report(region, name, value):
        # CloudWatch reads the metric from the printed line (embedded metric format)
        print(json.dumps({
            "_aws": {"Timestamp": int(now.timestamp() * 1000), "CloudWatchMetrics": [{
                "Namespace": "Family/Scratch", "Dimensions": [["Region"]], "Metrics": [{"Name": name}]}]},
            "Region": region, name: value}), flush=True)

    production = json.loads(os.environ["PRODUCTION"])
    expire(clients(), production, now, report, may_end_kept=not production)
