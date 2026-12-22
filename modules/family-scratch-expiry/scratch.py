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


def one(rds, db, known, now, say):
    """What one database counts as: "left", "ending" (in the run that gives it notice) or None. Raises if a call to end it fails."""
    name, made = db["DBInstanceIdentifier"], db.get("InstanceCreateTime")
    if name == known or (made is None and db.get("DBInstanceStatus") == "creating"):
        return None
    if made is None or not name.startswith(SCRATCH) or db.get("DeletionProtection") is not False:
        if made is not None and now - made <= LIFE:
            return None
        say(f"{name} is not an unprotected scratch database with a date, nor the known one: a person decides")
        return "left"
    if db.get("BackupRetentionPeriod"):
        # each day of it is another copy, and one that can outlive the database
        say(f"{name} keeps automated backups: set them to 0 days")
        return expiring(rds, db, now, say) or "left"
    return expiring(rds, db, now, say)


def expiring(rds, db, now, say):
    """What an unprotected scratch database counts as, by its age and its notice."""
    name, made = db["DBInstanceIdentifier"], db["InstanceCreateTime"]
    if now - made < LIFE - NOTICE:
        return None
    notice = marked(db, now)
    if notice is None:
        rds.add_tags_to_resource(ResourceName=db["DBInstanceArn"], Tags=[{"Key": MARK, "Value": f"{now.isoformat()} {db['DbiResourceId']}"}])
        say(f"{name} will be deleted in {NOTICE}: turn on its deletion protection to keep it")
        return "ending"
    if now - notice < NOTICE or now - made < LIFE:
        return None
    if db.get("DBInstanceStatus") != "deleting":
        rds.delete_db_instance(DBInstanceIdentifier=name, SkipFinalSnapshot=True, DeleteAutomatedBackups=True)
    return "left"


def kept(rds, backup, may_end, say):
    """What one automated backup counts as: "left" if it was kept after its database was deleted, or None."""
    if backup.get("Status") != "retained":
        return None  # of a database that is there, which is counted by itself
    of = backup["DBInstanceIdentifier"]
    if not (may_end and of.startswith(SCRATCH)):
        say(f"backups of {of} were kept after it was deleted: a person decides")
        return "left"
    rds.delete_db_instance_automated_backup(DBInstanceAutomatedBackupsArn=backup["DBInstanceAutomatedBackupsArn"])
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
        count = {"left": 0, "ending": 0}
        # each is reported by itself: a failure of the second must not lose the notice that the first gave
        try:
            for page in rds.get_paginator("describe_db_instances").paginate():
                for db in page["DBInstances"]:
                    try:
                        what = one(rds, db, production.get(region), now, lambda text: say(f"{region}: {text}"))
                    except Exception as error:
                        what = "left"
                        failures.append(f"{db['DBInstanceIdentifier']} in {region} was not ended ({type(error).__name__})")
                    if what:
                        count[what] += 1
            seen = True
        except Exception as error:
            seen = False
            failures.append(f"{region} was not listed ({type(error).__name__})")
        report(region, "DatabasesEnding", count["ending"])
        try:
            # Backups that somebody chose to keep when they deleted the database they were of.
            for page in rds.get_paginator("describe_db_instance_automated_backups").paginate():
                for backup in page["DBInstanceAutomatedBackups"]:
                    try:
                        what = kept(rds, backup, may_end_kept, lambda text: say(f"{region}: {text}"))
                    except Exception as error:
                        what = "left"
                        failures.append(f"backups of {backup['DBInstanceIdentifier']} in {region} were not deleted ({type(error).__name__})")
                    if what:
                        count[what] += 1
        except Exception as error:
            seen = False
            failures.append(f"backups in {region} were not listed ({type(error).__name__})")
        if seen or count["left"]:
            report(region, "DatabasesLeft", count["left"])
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
            "Region": region, name: value}))

    production = json.loads(os.environ["PRODUCTION"])
    expire(clients(), production, now, report, may_end_kept=not production)
