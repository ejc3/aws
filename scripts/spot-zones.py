"""Spot prices of every zone, for the program that starts the test machines (spot-zones.tf).

Every five minutes this writes one JSON object to S3: for each type on the list, each zone of the four US regions that
offers it, with the price now, the mean and the highest of 7 and 30 days, and AWS's placement score with its own time.
AWS keeps the price history (90 days), so the whole 30 days are read each time and nothing is stored but the record.

- A region that cannot be read is named in the record with its error, and has no rows. If none can be read nothing is
  written, so the record grows old and says so itself.
- A zone that offers a type but has no price is a row with null prices. A type a region does not offer is listed there.
- A mean weighs each price by how long it stood. A type with less history than the window says how many days it has.
- Placement scores are asked again when the ones in the record are an hour old. A question that fails keeps its old
  scores and their old time, and is asked again at the next run.
- AWS scores fewer than three types low whatever the capacity, so a zone that offers fewer of a group's types has a null
  score, and "score_types" says how many it offers.

The metric SpotZones/Complete (1 or 0) is what the alarm reads: see is_complete.

Event {"dry_run": true} returns the record and writes nothing, neither the object nor the metric.
"""
import datetime
import json
import os

import boto3
from botocore.config import Config

# Each group: "types" are in the record; "also" are only named in the score question (see score_questions).
GROUPS = json.loads(os.environ.get("GROUPS", "{}"))
# Lists of regions asked for scores together. AWS answers with its best ten zones, so a list holds at most ten.
REGION_SETS = json.loads(os.environ.get("REGION_SETS", "[]"))
BUCKET = os.environ.get("BUCKET", "")
KEY = os.environ.get("KEY", "")
SCORE_EVERY = datetime.timedelta(minutes=55)   # asked hourly: the run an hour later may start a little early
SCORE_STALE = datetime.timedelta(hours=3)
SCORE_TYPES = 3   # AWS's least number of types for a score that means anything
DAY = 86400.0
WINDOWS = (7, 30)

FORMAT = {
    "generated_at": "when the prices were asked for (UTC)",
    "regions": "what could not be read (error) and which types a region does not offer",
    "zones": {
        "price": "dollars an hour for the machine now, Linux Spot; null when AWS gives none",
        "core_hour": "price divided by cores",
        "mean_7d, high_7d, mean_30d, high_30d": "the machine's price over that time; a mean weighs each price by how long it stood",
        "history_days": "days of prices the 30-day figures rest on",
        "score": "1 to 10, AWS's guess that a request for ANY type of score_group gets one machine in that zone now; null: no answer, or score_types is under 3",
        "score_types": "how many types of score_group the zone offers; AWS scores fewer than 3 low whatever the capacity",
        "score_at": "when that score was read (UTC)",
    },
}

_clients = {}


def ec2(region):
    if region not in _clients:
        _clients[region] = boto3.client("ec2", region_name=region, config=Config(
            connect_timeout=3, read_timeout=10, retries={"total_max_attempts": 2}))
    return _clients[region]


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def stamp(when):
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(text):
    return datetime.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)


def error_code(error):
    return getattr(error, "response", {}).get("Error", {}).get("Code") or type(error).__name__


def log_failure(what, error):
    print(json.dumps({"failed": what, "error": error_code(error), "message": str(error)[:300]}))


def over_window(series, now, days):
    """(mean by time, highest, days covered) of `series`, [(time, price)] oldest first, over the last `days`. A price
    stands until the next one, so the price in force when the window opens counts from there."""
    opens = now - datetime.timedelta(days=days)
    total = seconds = 0.0
    highest = None
    for i, (since, price) in enumerate(series):
        until = series[i + 1][0] if i + 1 < len(series) else now
        stood = (min(until, now) - max(since, opens)).total_seconds()
        if stood > 0:
            total += price * stood
            seconds += stood
            highest = price if highest is None else max(highest, price)
    return (total / seconds if seconds else None), highest, seconds / DAY


def read_region(region, now):
    """(rows, types on the list the region does not offer). A row has everything but its score."""
    group_of = {t: name for name, g in GROUPS.items() for t in g["types"]}
    wanted = set(group_of).union(*(g["also"] for g in GROUPS.values()))
    client = ec2(region)
    zone_ids = {z["ZoneName"]: z["ZoneId"]
                for z in client.describe_availability_zones(AllAvailabilityZones=False)["AvailabilityZones"]}
    offered = set()
    for page in client.get_paginator("describe_instance_type_offerings").paginate(
            LocationType="availability-zone", Filters=[{"Name": "instance-type", "Values": sorted(wanted)}]):
        offered.update((o["InstanceType"], o["Location"]) for o in page["InstanceTypeOfferings"])
    listed = sorted((t, zone) for t, zone in offered if t in group_of)
    here = sorted({t for t, _ in listed})
    missing = sorted(set(group_of) - set(here))
    if not here:
        return [], missing
    cores = {t["InstanceType"]: t["VCpuInfo"]["DefaultCores"]
             for t in client.describe_instance_types(InstanceTypes=here)["InstanceTypes"]}
    history = {}
    # From StartTime on, and for each type and zone also the price that was in force at StartTime.
    for page in client.get_paginator("describe_spot_price_history").paginate(
            InstanceTypes=here, ProductDescriptions=["Linux/UNIX"],
            StartTime=now - datetime.timedelta(days=max(WINDOWS))):
        for p in page["SpotPriceHistory"]:
            history.setdefault((p["InstanceType"], p["AvailabilityZone"]), []).append((p["Timestamp"], float(p["SpotPrice"])))
    rows = []
    for t, zone in listed:
        series = sorted(history.get((t, zone), []))
        price = series[-1][1] if series else None
        row = {"type": t, "region": region, "zone": zone, "zone_id": zone_ids.get(zone), "cores": cores[t],
               "price": price, "core_hour": round(price / cores[t], 6) if price is not None else None}
        for days in WINDOWS:
            mean, highest, covered = over_window(series, now, days)
            row["mean_%dd" % days] = round(mean, 4) if mean is not None else None
            row["high_%dd" % days] = highest
        row["history_days"] = round(covered, 1)   # of the longest window, the last one
        group = GROUPS[group_of[t]]
        row["score_group"] = group_of[t]
        row["score_types"] = sum((other, zone) in offered for other in set(group["types"] + group["also"]))
        rows.append(row)
    return rows, missing


def score_questions():
    """{name: (group, types, regions)}. AWS: "you must specify at least three different instance types, otherwise Amazon
    EC2 will return a low Spot placement score" (asked for one type it never went above 3), so a question names a whole
    group, and a score speaks for the group. The questions never change with the answers: AWS may limit how many
    different ones an account asks in 24 hours, and repeating one is free of that limit."""
    return {"%s %s" % (name, "+".join(regions)): (name, sorted(g["types"] + g["also"]), regions)
            for name, g in GROUPS.items() for regions in REGION_SETS}


def ask_scores(types, regions):
    """{zone id: score}; the client is that of the first region."""
    scores, token = {}, None
    while True:
        more = {"NextToken": token} if token else {}
        answer = ec2(regions[0]).get_spot_placement_scores(
            InstanceTypes=types, TargetCapacity=1, SingleAvailabilityZone=True, RegionNames=regions, MaxResults=100, **more)
        scores.update({s["AvailabilityZoneId"]: int(s["Score"]) for s in answer["SpotPlacementScores"]})
        token = answer.get("NextToken")
        if not token:
            return scores


def read_scores(before, now):
    """{question: {types, read_at, scores}}: the answers in the record when younger than an hour, else new ones."""
    out = {}
    for name, (_, types, regions) in score_questions().items():
        old = before.get(name)
        if old and old["types"] != types:
            old = None
        if old and old["read_at"] and now - parse(old["read_at"]) < SCORE_EVERY:
            out[name] = old
            continue
        try:
            got = ask_scores(types, regions)
            if not got:
                raise RuntimeError("empty score answer")
            out[name] = {"types": types, "read_at": stamp(now), "scores": got}
        except Exception as error:   # scores are a help: prices are published without them
            log_failure("scores " + name, error)
            out[name] = old or {"types": types, "read_at": None, "scores": {}}
    return out


def survey(before, now):
    """The record. `before` is the one it replaces ({} when there is none)."""
    regions, zones = {}, []
    for region in [r for together in REGION_SETS for r in together]:
        try:
            rows, missing = read_region(region, now)
            zones += rows
            regions[region] = {"not_offered": missing}
        except Exception as error:   # one region's failure must not hide the others
            log_failure(region, error)
            regions[region] = {"error": error_code(error)}
    questions = read_scores(before.get("score_questions", {}), now)
    answers = {(group, r): questions[name] for name, (group, _, together) in score_questions().items() for r in together}
    for row in zones:
        answer = answers[row["score_group"], row["region"]]
        row["score"] = answer["scores"].get(row["zone_id"]) if row["score_types"] >= SCORE_TYPES else None
        row["score_at"] = answer["read_at"]
    return {"generated_at": stamp(now), "format": FORMAT, "regions": regions, "score_questions": questions, "zones": zones}


def is_complete(record, now):
    """Every region was read and has a price, and each group that can be scored in a region has a score there, no older
    than three hours. An answer with nothing in it counts as none."""
    for region in record["regions"]:
        rows = [z for z in record["zones"] if z["region"] == region]   # none when the region could not be read
        if all(z["price"] is None for z in rows):
            return False
        scored = {z["score_group"] for z in rows
                  if z["score"] is not None and now - parse(z["score_at"]) < SCORE_STALE}
        if {z["score_group"] for z in rows if z["score_types"] >= SCORE_TYPES} - scored:
            return False
    return True


def previous(s3):
    """The record being replaced, or {}: without it the scores are only asked again."""
    try:
        return json.loads(s3.get_object(Bucket=BUCKET, Key=KEY)["Body"].read())
    except Exception as error:
        log_failure("reading the record before this one", error)
        return {}


def lambda_handler(event, context):
    now = utc_now()
    s3 = boto3.client("s3")
    dry_run = bool((event or {}).get("dry_run"))
    record = survey(previous(s3), now)
    if not record["zones"]:
        raise RuntimeError("no region could be read; the record is left as it was")
    if dry_run:
        return record
    body = json.dumps(record, separators=(",", ":")).encode()
    s3.put_object(Bucket=BUCKET, Key=KEY, Body=body, ContentType="application/json", CacheControl="no-store")
    complete = is_complete(record, now)
    print(json.dumps({   # CloudWatch reads the metric out of this log line
        "_aws": {"Timestamp": int(now.timestamp() * 1000), "CloudWatchMetrics": [
            {"Namespace": "SpotZones", "Dimensions": [[]], "Metrics": [{"Name": "Complete", "Unit": "Count"}]}]},
        "Complete": int(complete), "rows": len(record["zones"]), "bytes": len(body),
        "missing": sorted(r for r, v in record["regions"].items() if "error" in v)}))
    return {"complete": complete, "rows": len(record["zones"]), "bytes": len(body)}
