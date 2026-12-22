#!/usr/bin/env python3
"""The trial copy for Costume Party's move between accounts (issue #1212), on the made-up buckets of
costume-copy-trial.tf only. Administration runs it on a jumpbox. It needs a boto3 that knows the exclusion filter
(1.45.6 does):

  terraform output -json costume_copy_trial > trial.json
  uv run --with boto3==1.45.6 scripts/costume-copy-trial.py trial.json fill       # the made-up files; about 2 hours
  uv run --with boto3==1.45.6 scripts/costume-copy-trial.py trial.json ready      # daily: has S3 expired expire/ yet?
  uv run --with boto3==1.45.6 scripts/costume-copy-trial.py trial.json copy not   # then once for each way
  uv run --with boto3==1.45.6 scripts/costume-copy-trial.py trial.json copy prefixes

`copy` sets the replication rule, copies what is there with a batch job, compares, runs the same job again (a retry must
change nothing), runs one that names holdem/ (S3 must refuse it), then changes files on the older side with replication
on and compares once more. It prints a report and keeps it in the trial's work bucket after each part. Run it once for
each way: it changes the older side. Exit codes: 0 done and every question answered yes; 1 failed; 2 wrong use; 3 not
ready yet; 4 done, and at least one answer is no (that is a result, not a fault).
"""
import csv
import hashlib
import io
import json
import sys
import time
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor

EXCLUDED = "holdem/"
# The second way names what is copied instead: every prefix `fill` uses but holdem/.
PREFIXES = ["empty", "expire/", "HOLDEM/", "holdem-other/", "many/", "null-id/", "odd names/", "other/", "probe/", "rooms/",
            "top-level", "unknown/"]
HANG = 6 * 3600  # one guard for each wait: it names what never came
# S3 gives no sign for either of these, so they are plain waits: a versioning change can take 15 minutes to reach all of
# S3 (AWS's own advice), and live copies come in no promised order.
SPREAD, SETTLE = 15 * 60, 10 * 60
MANY, MANY_BYTES = 3000, 20_000
LARGE, LARGE_BYTES = 20, 13_000_000


# ---------------------------------------------------------------------------------------------- plain parts (tested)
def included(key):
    return not key.startswith(EXCLUDED)


def kind(row, expired=()):
    """What a stored version is, for the report: each kind is a question of its own."""
    if row["marker"]:
        if row["id"] == "null":
            return "marker with the id null"
        return "marker made by S3's own expiry" if (row["key"], row["id"]) in expired else "marker made by a delete"
    return "file with the id null" if row["id"] == "null" else "file"


def compare(source, copy, expired=()):
    """Every version by key and id, on both sides. Which one is the newest is a question of its own (`newest`): one
    marker left out changes it for a file that came across whole."""
    a = {(r["key"], r["id"]): r for r in source if included(r["key"])}
    b = {(r["key"], r["id"]): r for r in copy}
    kinds = {}
    samples = []
    for at in sorted(a):
        row = a[at]
        tally = kinds.setdefault(kind(row, expired), {"same": 0, "missing": 0, "different": 0})
        other = b.get(at)
        wrong = ["missing"] if other is None else [f for f in ("marker", "at", "size", "sha256") if row[f] != other[f]]
        tally["same" if not wrong else "missing" if other is None else "different"] += 1
        if wrong and len(samples) < 40:
            samples.append({"key": at[0], "id": at[1], "kind": kind(row, expired), "wrong": wrong})
    return {
        "kinds": kinds,
        "extra": sorted([list(at) for at in b if at not in a and included(at[0])])[:40],
        "excluded_that_crossed": sorted([list(at) for at in b if not included(at[0])])[:40],
        "samples": samples,
    }


def newest(rows):
    """What a plain read finds, for each key: which version is the newest, and whether that is a file or a marker."""
    return sorted([r["key"], r["id"], r["marker"]] for r in rows if r["latest"] and included(r["key"]))


def whole(result, name=None):
    """True when versions of that kind (every kind, without a name) were there, and all came across unchanged."""
    kinds = [result["kinds"][name]] if name in result["kinds"] else [] if name else list(result["kinds"].values())
    return bool(kinds) and all(t["missing"] == 0 and t["different"] == 0 for t in kinds)


def all_said(job, words):
    """True when the job's report has every task it was asked for, and each says one of `words`."""
    return job["asked"] > 0 and sum(job["tasks"].values()) == job["asked"] and all(name in words for name in job["tasks"])


def answers(first, last, seen):
    """The questions of issue #1212, each yes or no. `first`: the comparison after the copy. `last`: after the changes."""
    return {
        "every file kept its version id, date and content": whole(first, "file"),
        "files with the id null came across": whole(first, "file with the id null"),
        "delete markers came across": whole(first, "marker made by a delete"),
        "delete markers with the id null came across": whole(first, "marker with the id null"),
        "delete markers made by S3's own expiry came across": whole(first, "marker made by S3's own expiry"),
        "the newest version of every file is the same on both sides": seen["first"]["source"] == seen["first"]["copy"],
        "nothing under holdem/ crossed, whether changed, deleted or named in a list":
            not first["excluded_that_crossed"] and not last["excluded_that_crossed"] and all_said(seen["holdem_job"], [t for t in seen["holdem_job"]["tasks"] if t.startswith("failed")]),
        # S3 expires nothing that it has marked as waiting to be copied, or as failed (AWS says so).
        "a new file under holdem/ is left unmarked, so that S3 still cleans up there": seen["holdem_mark"] == "none",
        "nothing is on the newer side that was not on the older": not first["extra"],
        "running the copy again copied the same again, and changed nothing":
            seen["retry_changed_nothing"] and all_said(seen["retry_job"], seen["retry_job"]["tasks"]) and seen["retry_job"] == seen["first_job"],
        "after changes made during the copy, both sides are the same again": seen["late_arrived"] and whole(last) and seen["last"]["source"] == seen["last"]["copy"],
        "a version deleted for good on the older side is found by the comparison": last["extra"] == [seen["deleted_for_good"]],
    }


def manifest(bucket, rows, wanted=included):
    """The list of what to copy, as S3 Batch reads it: bucket, key (URL-encoded), version id."""
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    for r in rows:
        if wanted(r["key"]):
            w.writerow([bucket, urllib.parse.quote(r["key"], safe="/"), r["id"]])
    return out.getvalue().encode()


def rule(way, copy, copy_account, role):
    filters = [{"Not": {"Prefix": EXCLUDED}}] if way == "not" else [{"Prefix": p} for p in PREFIXES]
    return {
        "Role": role,
        "Rules": [{
            "ID": f"trial-{i}", "Priority": i, "Status": "Enabled", "Filter": where,
            "DeleteMarkerReplication": {"Status": "Enabled"},
            "Destination": {"Bucket": f"arn:aws:s3:::{copy}", "Account": copy_account},
        } for i, where in enumerate(filters, 1)],
    }


def tasks(report_rows):
    """A completion report's outcomes, counted. Its columns: bucket, key, version, status, error, http, result."""
    out = {}
    for r in report_rows:
        name = " ".join(x for x in (r[3], r[4]) if x)
        out[name] = out.get(name, 0) + 1
    return out


# ------------------------------------------------------------------------------------------------------------- AWS
class Aws:
    """Clients as the trial's own roles, never as administration; made again before their hour is over."""

    def __init__(self, conf):
        import boto3
        from botocore.config import Config
        self.boto3, self.conf, self.made, self.at = boto3, conf, {}, float("-inf")
        self.config = Config(retries={"max_attempts": 10, "mode": "standard"}, max_pool_connections=40)

    def _as(self, session, role):
        c = session.client("sts").assume_role(RoleArn=role, RoleSessionName="costume-copy-trial")["Credentials"]
        return self.boto3.Session(c["AccessKeyId"], c["SecretAccessKey"], c["SessionToken"], region_name=self.conf["region"])

    def get(self, name):
        if time.monotonic() - self.at > 40 * 60:
            here = self.boto3.Session(region_name=self.conf["region"])
            older = self._as(self._as(here, self.conf["admin"]["source"]), self.conf["operator"])
            newer = self._as(self._as(here, self.conf["admin"]["copy"]), self.conf["reader"])
            self.made = {"source": older.client("s3", config=self.config), "jobs": older.client("s3control", config=self.config),
                         "copy": newer.client("s3", config=self.config)}
            self.at = time.monotonic()
        return self.made[name]


def wait(what, look, every=10, guard=HANG):
    """Asks S3 until `look` answers: there is no event to wait on in an account with nothing else in it."""
    end = time.monotonic() + guard
    while True:
        got = look()
        if got:
            return got
        if time.monotonic() > end:
            raise TimeoutError(f"never came: {what}")
        time.sleep(every)


def stored(client, bucket, contents=True, known=None):
    """Every version in the bucket. `known`: contents already read, by key, id and size (a version never changes)."""
    rows = []
    for page in client.get_paginator("list_object_versions").paginate(Bucket=bucket):
        for v in page.get("Versions", []):
            rows.append({"key": v["Key"], "id": v["VersionId"], "latest": v["IsLatest"], "marker": False,
                         "size": v["Size"], "at": v["LastModified"].isoformat(), "sha256": None})
        for m in page.get("DeleteMarkers", []):
            rows.append({"key": m["Key"], "id": m["VersionId"], "latest": m["IsLatest"], "marker": True,
                         "size": 0, "at": m["LastModified"].isoformat(), "sha256": None})
    known = {} if known is None else known

    def read(r):
        at = (r["key"], r["id"], r["size"])
        if at not in known:
            h = hashlib.sha256()
            for part in client.get_object(Bucket=bucket, Key=r["key"], VersionId=r["id"])["Body"].iter_chunks(1 << 20):
                h.update(part)
            known[at] = h.hexdigest()
        r["sha256"] = known[at]

    if contents:
        with ThreadPoolExecutor(32) as pool:
            list(pool.map(read, [r for r in rows if not r["marker"] and included(r["key"])]))
    return rows


def content(name, size=200):
    return (hashlib.sha256(name.encode()).digest() * (size // 32 + 1))[:size]


def filled(s3, work, way):
    """Whether `fill` finished for this way: a file it writes at its very end."""
    return any(o["Key"] == f"filled-{way}" for o in s3.list_objects_v2(Bucket=work, Prefix=f"filled-{way}").get("Contents", []))


def fill(get, work, way, bucket, many=MANY, large=LARGE):
    """`get` gives the client at each use: this takes longer than one set of credentials lasts."""
    if filled(get(), work, way):
        return "was filled already"
    put = lambda key, body=None: get().put_object(Bucket=bucket, Key=key, Body=content(key) if body is None else body)
    delete = lambda key: get().delete_object(Bucket=bucket, Key=key)

    def versioning(status):
        get().put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": status})
        wait(f"versioning {status}", lambda: get().get_bucket_versioning(Bucket=bucket).get("Status") == status)
        time.sleep(SPREAD)
    left = stored(get(), bucket, contents=False)
    if left:  # an earlier fill stopped partway: begin again
        for row in left:
            get().delete_object(Bucket=bucket, Key=row["key"], VersionId=row["id"])
        versioning("Suspended")
    # Before versioning: the id "null".
    put("null-id/kept")
    put("null-id/written-again")
    put("null-id/deleted")
    put("null-id/marker")
    versioning("Enabled")
    put("null-id/written-again", b"second")
    delete("null-id/deleted")
    # A marker with the id "null": a delete while versioning is suspended.
    versioning("Suspended")
    delete("null-id/marker")
    versioning("Enabled")
    for body in (b"one", b"two", b"two", b"three"):  # two versions with the same content
        put("rooms/ROOM.json", body)
    put("rooms/DELETED.json")
    delete("rooms/DELETED.json")
    put("rooms/BACK.json", b"before")
    delete("rooms/BACK.json")
    put("rooms/BACK.json", b"after")
    delete("rooms/ONLY-A-MARKER.json")
    for key in ("top-level", "unknown/deep/er", "holdem-other/x", "other/holdem/x", "HOLDEM/x",
                "odd names/a b+c%20d&é,\"q\".json", "empty"):
        put(key, b"" if key == "empty" else None)
    for key in ("holdem/rooms/A.json", "holdem/x"):
        put(key)
    put("holdem/x", b"second")
    delete("holdem/x")
    for i in range(5):
        put(f"expire/clip-{i}")
    with ThreadPoolExecutor(32) as pool:
        list(pool.map(lambda i: put(f"many/{i % 500}", content(f"many {i}", MANY_BYTES)), range(many)))
        list(pool.map(lambda i: put("rooms/LARGE.json", content(f"large {i}", LARGE_BYTES)), range(large)))
    rows = stored(get(), bucket, contents=False)
    count = lambda want: sum(kind(r) == want for r in rows)
    got = {"file with the id null": count("file with the id null"), "marker with the id null": count("marker with the id null"),
           "marker made by a delete": count("marker made by a delete"),
           "many": sum(r["key"].startswith("many/") for r in rows), "large": sum(r["key"] == "rooms/LARGE.json" for r in rows)}
    want = {"file with the id null": 3, "marker with the id null": 1, "marker made by a delete": 5, "many": many, "large": large}
    if got != want:
        raise SystemExit(f"{bucket}: filled wrongly, run `fill` again. Wanted {want}, got {got}")
    get().put_object(Bucket=work, Key=f"filled-{way}", Body=b"")
    return "filled"


def expired(rows):
    """The markers S3 made itself: only it deletes anything under expire/."""
    return {(r["key"], r["id"]) for r in rows if r["marker"] and r["key"].startswith("expire/")}


def batch(aws, conf, way, rows, step, wanted=included):
    s3, bucket, work = aws.get("source"), conf["source"][way], conf["work"]
    name = f"lists/{way}-{step}-{uuid.uuid4().hex[:8]}.csv"
    etag = s3.put_object(Bucket=work, Key=name, Body=manifest(bucket, rows, wanted))["ETag"].strip('"')
    start = time.monotonic()
    job = aws.get("jobs").create_job(
        AccountId=conf["account"], ConfirmationRequired=False, Priority=1, RoleArn=conf["batch"], ClientRequestToken=uuid.uuid4().hex,
        Operation={"S3ReplicateObject": {}},
        Manifest={"Spec": {"Format": "S3BatchOperations_CSV_20180820", "Fields": ["Bucket", "Key", "VersionId"]},
                  "Location": {"ObjectArn": f"arn:aws:s3:::{work}/{name}", "ETag": etag}},
        Report={"Bucket": f"arn:aws:s3:::{work}", "Format": "Report_CSV_20180820", "Enabled": True,
                "Prefix": f"reports/{way}-{step}", "ReportScope": "AllTasks"})["JobId"]

    def ended():
        j = aws.get("jobs").describe_job(AccountId=conf["account"], JobId=job)["Job"]
        return j if j["Status"] in ("Complete", "Failed", "Cancelled") else None

    j = wait(f"the end of the batch job ({way}, {step})", ended)
    seconds = round(time.monotonic() - start)
    # A job whose every task is refused may end as Failed: for holdem/ that is the answer hoped for.
    if j["Status"] != "Complete" and not (j["Status"] == "Failed" and wanted is not included):
        raise RuntimeError(f"the batch job {j['Status']}: {json.dumps(j.get('FailureReasons', []))}")
    lines = []
    for page in aws.get("source").get_paginator("list_objects_v2").paginate(Bucket=work, Prefix=f"reports/{way}-{step}/job-{job}/results/"):
        for o in page.get("Contents", []):
            body = aws.get("source").get_object(Bucket=work, Key=o["Key"])["Body"].read().decode()
            lines += [r for r in csv.reader(io.StringIO(body)) if r]
    return {"seconds": seconds, "asked": sum(wanted(r["key"]) for r in rows), "tasks": tasks(lines)}


def copy(aws, conf, way):
    source, target = conf["source"][way], conf["copy"][way]
    s3 = aws.get("source")
    gone_by_expiry = expired(stored(s3, source, contents=False))
    if not filled(s3, conf["work"], way) or len({k for k, _ in gone_by_expiry}) < 5:
        return None
    s3.put_bucket_replication(Bucket=source, ReplicationConfiguration=rule(
        way, target, conf["admin"]["copy"].split(":")[4], conf["replication"][way]))

    # The rule is on once a new file crosses.
    def crossed():
        # A file put before the rule had spread is never copied, so each look puts one more.
        s3.put_object(Bucket=source, Key=f"probe/{uuid.uuid4().hex}", Body=b"probe")
        return any(r["key"].startswith("probe/") for r in stored(aws.get("copy"), target, contents=False))
    wait("a new file on the newer side", crossed)

    seconds, seen = {}, {}
    known = {"source": {}, "copy": {}}
    report = {"way": way, "seconds": seconds}

    def save():
        """Kept after each part, so that a run cut short still leaves what it found."""
        aws.get("source").put_object(Bucket=conf["work"], Key=f"trial-{way}.json",
                                     Body=json.dumps(report, indent=2, ensure_ascii=False).encode())

    def both(step, again=False):
        start = time.monotonic()
        if again:
            known["copy"] = {}  # read every byte of the newer side once more
        a = stored(aws.get("source"), source, known=known["source"])
        b = stored(aws.get("copy"), target, known=known["copy"])
        seconds[f"compare, {step}"] = round(time.monotonic() - start)
        report[step] = compare(a, b, gone_by_expiry)
        seen[step] = {"source": newest(a), "copy": newest(b)}
        return a, b

    before = stored(aws.get("source"), source, contents=False)
    report.update({"versions": len(before), "bytes": sum(r["size"] for r in before if included(r["key"]))})
    report["jobs"] = {"first": batch(aws, conf, way, before, "first")}
    a, copied = both("first")
    report["found on one side only"] = [x for x in seen["first"]["source"] + seen["first"]["copy"]
                                      if (x in seen["first"]["source"]) != (x in seen["first"]["copy"])][:40]
    save()
    report["jobs"]["again"] = batch(aws, conf, way, before, "again")
    seen["first_job"], seen["retry_job"] = [{k: report["jobs"][j][k] for k in ("asked", "tasks")} for j in ("first", "again")]
    _, copied_again = both("again", again=True)
    order = lambda rows: sorted(rows, key=lambda r: (r["key"], r["id"]))
    seen["retry_changed_nothing"] = order(copied) == order(copied_again)
    save()

    # A list that names holdem/ all the same.
    report["jobs"]["holdem"] = batch(aws, conf, way, before, "holdem", wanted=lambda key: not included(key))
    seen["holdem_job"] = report["jobs"]["holdem"]
    save()

    # Now as if people were still using the older side.
    s3 = aws.get("source")
    start = time.monotonic()
    # holdem/ first, so what would cross has had longer than the two that must.
    s3.put_object(Bucket=source, Key="holdem/rooms/LATE.json", Body=b"late")
    s3.delete_object(Bucket=source, Key="holdem/rooms/A.json")
    late = s3.put_object(Bucket=source, Key="rooms/ROOM.json", Body=b"late")["VersionId"]
    marker = s3.delete_object(Bucket=source, Key="rooms/BACK.json")["VersionId"]
    doomed = next(r for r in a if r["key"] == "many/0" and not r["latest"] and not r["marker"])
    s3.delete_object(Bucket=source, Key=doomed["key"], VersionId=doomed["id"])
    seen["deleted_for_good"] = [doomed["key"], doomed["id"]]

    def arrived():
        return {late, marker} <= {r["id"] for r in stored(aws.get("copy"), target, contents=False)}

    def status():
        said = aws.get("source").head_object(Bucket=source, Key="holdem/rooms/LATE.json").get("ReplicationStatus", "none")
        return said if said != "PENDING" else None

    try:
        wait("the late changes on the newer side", arrived)
        seen["late_arrived"] = True
        seconds["changes to arrive"] = round(time.monotonic() - start)
    except TimeoutError:
        seen["late_arrived"] = False
    time.sleep(SETTLE)
    # The new holdem/ file's own mark is a question too.
    try:
        seen["holdem_mark"] = wait("what S3 says of a new file under holdem/", status, guard=1800)
    except TimeoutError:
        seen["holdem_mark"] = "still PENDING after half an hour"
    report["a new file under holdem/ is marked"] = seen["holdem_mark"]
    both("last")
    report["answers"] = answers(report["first"], report["last"], seen)
    save()
    return report


def main(argv):
    if len(argv) not in (2, 3) or argv[1] not in ("fill", "ready", "copy") or (argv[1] == "copy") != (len(argv) == 3):
        print(__doc__, file=sys.stderr)
        return 2
    with open(argv[0]) as f:
        conf = json.load(f)
    names = [*conf["source"].values(), *conf["copy"].values(), conf["work"]]
    if not all(n.startswith("costume-copy-trial-") for n in names):
        print("refused: these are not the trial's buckets", file=sys.stderr)
        return 2
    aws = Aws(conf)
    if argv[1] == "fill":
        for way, bucket in conf["source"].items():
            print(f"{way}: " + fill(lambda: aws.get("source"), conf["work"], way, bucket))
        print("Now S3 has to expire expire/ by itself, which takes a day or two: `ready` says when.")
        return 0
    if argv[1] == "ready":
        s3 = aws.get("source")
        waiting = [w for w, b in conf["source"].items() if not filled(s3, conf["work"], w) or len({k for k, _ in expired(stored(s3, b, contents=False))}) < 5]
        print("not yet: " + ", ".join(waiting) if waiting else "ready")
        return 3 if waiting else 0
    if argv[2] not in conf["source"]:
        print("the way is one of: " + ", ".join(sorted(conf["source"])), file=sys.stderr)
        return 2
    report = copy(aws, conf, argv[2])
    if report is None:
        print("not yet: `fill` has not finished, or S3 has not expired expire/")
        return 3
    print(json.dumps(report, indent=2, ensure_ascii=False))
    for question, yes in report["answers"].items():
        print(("yes  " if yes else "NO   ") + question)
    return 0 if all(report["answers"].values()) else 4


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
