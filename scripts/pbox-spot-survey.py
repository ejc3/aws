"""Nightly spot survey for the parallel boxes (pbox-spot-survey.tf).

For every pbox flavor (pbox-flavors.tf), in every region a pbox may launch in, this reads the two things that decide
whether `pbox up FLAVOR` will get a box and what it will cost:

- the spot placement score (1-10, how likely a spot request for one of the flavor's types is to be fulfilled) of each
  AZ, the same question `pbox capacity` asks live (GetSpotPlacementScores, target capacity 1, single AZ);
- the current spot price of the cheapest of the flavor's types in each AZ (DescribeSpotPriceHistory, Linux/UNIX).

It writes a compact summary to one SSM parameter, which scripts/parallel-box.sh reads to show, beside each flavor in
its menu, how available and how cheap it is: at home (the AZ `pbox up` uses) and at the best other AZ (what
`--fallback` would find). Agents pick a flavor from that menu.

Only types a region offers are asked about (DescribeInstanceTypeOfferings), so a type not yet launched there (or not
at all) never fails the question for the others. A flavor whose question fails is published with its error, and the
run fails afterwards, so the Errors alarm fires; the other flavors are still published.

Event {"dry_run": true} prints the summary and writes nothing.
"""
import datetime
import json
import os

import boto3

REGIONS = [r for r in os.environ.get("REGIONS", "").split(",") if r]
HOME_REGION = os.environ.get("HOME_REGION", "")
HOME_AZ = os.environ.get("HOME_AZ", "")
FLAVORS = json.loads(os.environ.get("FLAVORS", "{}"))
PARAMETER = os.environ.get("PARAMETER", "")
PARAMETER_REGION = os.environ.get("PARAMETER_REGION", "us-west-1")
BEST = 3  # other AZs kept per flavor, best first

_clients = {}


def ec2(region):
    if region not in _clients:
        _clients[region] = boto3.client("ec2", region_name=region)
    return _clients[region]


def offered(region, types):
    """The subset of `types` the region offers (in any AZ)."""
    out = set()
    pages = ec2(region).get_paginator("describe_instance_type_offerings").paginate(
        LocationType="region", Filters=[{"Name": "instance-type", "Values": sorted(types)}])
    for page in pages:
        out.update(o["InstanceType"] for o in page.get("InstanceTypeOfferings", []))
    return out


def zone_names(region):
    """AZ id -> this account's AZ name. The placement score API answers in ids."""
    zones = ec2(region).describe_availability_zones(AllAvailabilityZones=False)["AvailabilityZones"]
    return {z["ZoneId"]: z["ZoneName"] for z in zones}


def spot_prices(region, types):
    """{(type, az): current price} for the region's Linux/UNIX spot prices."""
    prices = {}
    if not types:
        return prices
    pages = ec2(region).get_paginator("describe_spot_price_history").paginate(
        InstanceTypes=sorted(types), ProductDescriptions=["Linux/UNIX"],
        StartTime=datetime.datetime.now(datetime.timezone.utc))
    for page in pages:
        for p in page.get("SpotPriceHistory", []):
            key = (p["InstanceType"], p["AvailabilityZone"])
            prices.setdefault(key, float(p["SpotPrice"]))   # newest first; keep the first seen
    return prices


def placement_scores(types, regions, names):
    """{az name: score} for single-AZ placement of one instance of any of `types` in `regions`. Every page is read,
    though in practice the API answers its top ten AZs in one page."""
    scores, token = {}, None
    while True:
        args = dict(InstanceTypes=sorted(types), TargetCapacity=1, SingleAvailabilityZone=True, RegionNames=regions,
                    MaxResults=100)
        if token:
            args["NextToken"] = token
        answer = ec2(HOME_REGION).get_spot_placement_scores(**args)
        for s in answer.get("SpotPlacementScores", []):
            az = names.get(s.get("Region"), {}).get(s.get("AvailabilityZoneId"))
            if az:
                scores[az] = int(s["Score"])
        token = answer.get("NextToken")
        if not token:
            return scores


def summarize(flavor, types, offers, names, prices):
    """One flavor's entry: its home AZ and the best other AZs, each [score, az, $/hr, cheapest type]."""
    regions = [r for r in REGIONS if offers[r] & set(types)]
    if not regions:
        return {"error": "offered in none of " + ",".join(REGIONS)}
    asked = sorted(set(types) & set().union(*(offers[r] for r in regions)))
    scores = placement_scores(asked, regions, names)
    # The API answers only its top ten AZs (no further page, whatever MaxResults says), so with many AZs tied the home AZ
    # can be left out. Ask the home region alone then: `pbox up` launches there first.
    home_types = sorted(set(types) & offers.get(HOME_REGION, set()))
    if HOME_AZ not in scores and home_types and len(regions) > 1:
        scores.update(placement_scores(home_types, [HOME_REGION], names))

    def cheapest(az):
        here = [(prices[(t, az)], t) for t in types if (t, az) in prices]
        return min(here) if here else (None, None)

    def entry(az):
        price, t = cheapest(az)
        return [scores.get(az), az, round(price, 4) if price is not None else None, t]

    others = sorted((az for az in scores if az != HOME_AZ),
                    key=lambda az: (-scores[az], cheapest(az)[0] if cheapest(az)[0] is not None else 1e9, az))
    out = {"home": entry(HOME_AZ), "best": [entry(az) for az in others[:BEST]]}
    # AWS scores a request naming fewer than three types low whatever the capacity (the storage flavors have two), so
    # such a score says little about scarcity: the menu says so rather than steering agents away from the flavor.
    if len(asked) < 3:
        out["types"] = len(asked)
    return out


def survey():
    all_types = sorted({t for types in FLAVORS.values() for t in types})
    offers = {r: offered(r, all_types) for r in REGIONS}
    names = {r: zone_names(r) for r in REGIONS}
    prices = {}
    for r in REGIONS:
        prices.update(spot_prices(r, offers[r]))
    out, failed = {}, []
    for flavor, types in FLAVORS.items():
        try:
            out[flavor] = summarize(flavor, types, offers, names, prices)
        except Exception as error:   # one flavor's failure must not hide the others
            code = getattr(error, "response", {}).get("Error", {}).get("Code") or type(error).__name__
            out[flavor] = {"error": code}
            failed.append(flavor)
            print(json.dumps({"flavor": flavor, "error": code, "message": str(error)[:300]}))
    summary = {
        "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "home": {"region": HOME_REGION, "az": HOME_AZ},
        "format": "flavor: home and best = [score 1-10 or null, az, cheapest spot $/hr or null, that type]",
        "flavors": out,
    }
    return summary, failed


def lambda_handler(event, context):
    summary, failed = survey()
    body = json.dumps(summary, separators=(",", ":"), sort_keys=True)
    print(json.dumps({"flavors": len(summary["flavors"]), "failed": failed, "bytes": len(body)}))
    if not (event or {}).get("dry_run"):
        boto3.client("ssm", region_name=PARAMETER_REGION).put_parameter(
            Name=PARAMETER, Value=body, Type="String", Tier="Advanced", Overwrite=True)
    if failed:
        raise RuntimeError("spot survey failed for " + ", ".join(failed))
    return {"flavors": len(summary["flavors"]), "bytes": len(body), "dry_run": bool((event or {}).get("dry_run"))}
