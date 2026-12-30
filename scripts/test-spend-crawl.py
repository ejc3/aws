#!/usr/bin/env python3
"""scripts/spend-crawl.py and spend-crawl.tf: billed counters become attributed rows that add up exactly, the AWS export
replaces the estimate for the hours it covers (never both), GitHub stays inert until configured, the rollup has the
shape the dashboard reads, and no key or viewer URL reaches a log or the bucket. Offline: fake APIs and AWS clients."""
import contextlib
import csv
import datetime
import gzip
import importlib.util
import io
import json
import re
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("spend_crawl", ROOT / "scripts" / "spend-crawl.py")
sc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sc)
TF = (ROOT / "spend-crawl.tf").read_text()
AI_TF = (ROOT / "dev-ai-services.tf").read_text()
WORKFLOW = (ROOT / ".github" / "workflows" / "lambda-tests.yml").read_text()

RC_KEY = "rc_live_TESTKEY_0123456789abcdef"
BB_KEY = "bb_live_TESTKEY_fedcba9876543210"
GH_TOKEN = "github_pat_TESTTOKEN_0123456789"
DS_KEY = "sk-deepseekTESTKEY0123456789"
SD_KEY = "sdTESTKEY0123456789abc"
EXA_KEY = "exa-service-TESTKEY-0123456789"
CF_TOKEN = "cfTESTTOKEN0123456789abcdef"
VIEWER_TOKEN = "eyJVIEWERTOKEN.secret.part"
NOW = 1_800_000_000.0  # 2027-01-15T08:00:00Z
UTC = datetime.timezone.utc
ENV = {"BUCKET": "spend-crawl-123", "ACCOUNT_ID": "123", "METRIC_NAMESPACE": "Spend",
       "RUN_CLOUD_SECRET_ID": "run-cloud/api-key", "BROWSERBASE_SECRET_ID": "browserbase/credentials",
       "GITHUB_SECRET_ID": "spend-crawl/github", "CUR_PREFIX": "cur", "CUR_EXPORT_NAME": "spend-crawl",
       "CUR_SETTLE_HOURS": "6", "ESTIMATE_REGIONS": "us-west-1", "BROWSERBASE_USD_PER_MINUTE": "0.002",
       "BROWSERBASE_USD_PER_GB": "12", "DEEPSEEK_SECRET_ID": "deepseek/api-key",
       "SCRAPINGDOG_SECRET_ID": "scrapingdog/api-key", "SCRAPINGDOG_USD_PER_CREDIT": "0.00009", "EXA_SECRET_ID": "spend-crawl/exa",
       "CF_OBSERVABILITY_SECRET_ID": "cloudflare-observability-token", "CF_ACCOUNT_ID": "acct123", "CF_BROWSER_USD_PER_HOUR": "0.09"}


def iso(t):
    return datetime.datetime.fromtimestamp(t, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class ClientError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeS3:
    def __init__(self):
        self.objects, self.puts = {}, []

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise ClientError("NoSuchKey")
        return {"Body": io.BytesIO(self.objects[Key])}

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise ClientError("404")
        return {"ETag": '"%d"' % hash(self.objects[Key])}

    def list_objects_v2(self, Bucket, Prefix, ContinuationToken=None):
        keys = sorted(k for k in self.objects if k.startswith(Prefix))
        return {"Contents": [{"Key": k, "ETag": '"%d"' % hash(self.objects[k]),
                              "LastModified": datetime.datetime.fromtimestamp(NOW, UTC)} for k in keys]}

    def put_object(self, Bucket, Key, Body, **kw):
        self.objects[Key] = Body
        self.puts.append(Key)

    def text(self, key):
        body = self.objects[key]
        return gzip.decompress(body).decode() if body[:2] == b"\x1f\x8b" else body.decode()


class FakeSM:
    def __init__(self, values):
        self.values = values

    def get_secret_value(self, SecretId):
        if self.values.get(SecretId) is None:
            raise ClientError("ResourceNotFoundException")
        return {"SecretString": self.values[SecretId]}


class FakeCW:
    def __init__(self):
        self.data = []

    def put_metric_data(self, Namespace, MetricData):
        assert Namespace == "Spend"
        self.data.extend(MetricData)

    def value(self, name, **dims):
        want = [{"Name": k, "Value": v} for k, v in dims.items()]
        return [d["Value"] for d in self.data if d["MetricName"] == name and d.get("Dimensions", []) == want]


class FakePricing:
    def get_products(self, ServiceCode, Filters, MaxResults):
        f = {x["Field"]: x["Value"] for x in Filters}
        price = {"m7g.2xlarge": "0.3808"}.get(f["instanceType"])
        if not price:
            return {"PriceList": []}
        return {"PriceList": [json.dumps({"terms": {"OnDemand": {"a": {"priceDimensions": {"b": {"pricePerUnit": {"USD": price}}}}}}})]}


class FakeEC2:
    def __init__(self, instances):
        self.instances = instances

    def describe_instances(self, **kw):
        return {"Reservations": [{"Instances": self.instances}]}

    def describe_spot_price_history(self, **kw):
        return {"SpotPriceHistory": [{"AvailabilityZone": kw["AvailabilityZone"], "InstanceType": t, "SpotPrice": "1.0",
                                      "Timestamp": datetime.datetime.fromtimestamp(NOW - 600, UTC)}
                                     for t in kw["InstanceTypes"]]}


def instance(iid, name, itype, launched_min, state="running", spot=False, tags=None, ended_min=None):
    inst = {"InstanceId": iid, "InstanceType": itype, "State": {"Name": state},
            "LaunchTime": datetime.datetime.fromtimestamp(NOW - launched_min * 60, UTC),
            "Placement": {"AvailabilityZone": "us-west-1a"},
            "Tags": [{"Key": "Name", "Value": name}] + [{"Key": k, "Value": v} for k, v in (tags or {}).items()]}
    if spot:
        inst["InstanceLifecycle"] = "spot"
    if ended_min is not None:
        t = datetime.datetime.fromtimestamp(NOW - ended_min * 60, UTC).strftime("%Y-%m-%d %H:%M:%S")
        inst["StateTransitionReason"] = "User initiated (%s GMT)" % t
    return inst


class FakeAPI:
    """run.cloud, Browserbase and GitHub over one transport; counters are set per crawl."""

    def __init__(self):
        self.rc_usage = [{"meter": "simulator.ios", "seconds": 100, "costUsd": 1.0}]
        self.rc_ios = [{"id": "s1", "status": "released", "displayName": "gww-xct-1", "tags": {"repo": "dolphin-labs-hq/dolphin-labs", "user": "ejc3", "run": "42"},
                        "createdAt": iso(NOW - 600), "releasedAt": iso(NOW - 300), "url": "https://ios.example/?token=" + VIEWER_TOKEN},
                       {"id": "s2", "status": "active", "displayName": "agent-two", "tags": {},
                        "createdAt": iso(NOW - 900), "url": "https://ios.example/?token=" + VIEWER_TOKEN}]
        self.bb_minutes = 100
        self.gh_items = {}
        self.ds_balance = "50.00"
        self.sd_used = 1000
        self.exa_cost = {}       # (key id, day) -> usd
        self.cf_hours = []       # [(hour epoch, ms, sessions)]
        self.cf_errors = None
        self.calls = []
        self.posts = []
        self.fail = set()

    def __call__(self, method, url, headers, timeout, data=None):
        self.calls.append(url)
        if data is not None:
            self.posts.append(json.loads(data))
        for prefix in self.fail:
            if url.startswith(prefix):
                return 500, b'{"error": "boom ' + RC_KEY.encode() + b'"}'
        if url.startswith("https://api.deepseek.com"):
            assert headers["Authorization"] == "Bearer " + DS_KEY and url.endswith("/user/balance")
            return 200, json.dumps({"is_available": True, "balance_infos": [
                {"currency": "USD", "total_balance": self.ds_balance, "granted_balance": "0.00",
                 "topped_up_balance": self.ds_balance}]}).encode()
        if url.startswith("https://api.scrapingdog.com/account?"):
            assert "api_key=" + SD_KEY in url
            # The real answer echoes the key and the account's address: neither may reach a log or a row.
            return 200, json.dumps({"requestLimit": 1000100, "requestUsed": self.sd_used, "api_key": SD_KEY,
                                    "email": "owner@example.com", "validity": 20}).encode()
        if url.startswith(sc.EXA_ADMIN):
            assert headers["x-api-key"] == EXA_KEY
            kid = url.split("/api-keys/")[1].split("/")[0]
            start = dict(p.split("=", 1) for p in url.split("?")[1].split("&"))["start_date"]
            day = urllib.parse.unquote(start)[:10]
            return 200, json.dumps({"id": kid, "total_cost_usd": self.exa_cost.get((kid, day), 0)}).encode()
        if url == sc.CF_GRAPHQL:
            assert headers["Authorization"] == "Bearer " + CF_TOKEN and method == "POST"
            if self.cf_errors:
                return 200, json.dumps({"data": None, "errors": self.cf_errors}).encode()
            groups = [{"count": n, "sum": {"totalSessionDurationMs": ms},
                       "dimensions": {"datetimeHour": datetime.datetime.fromtimestamp(h, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}}
                      for h, ms, n in self.cf_hours]
            return 200, json.dumps({"data": {"viewer": {"accounts": [
                {"browserRenderingBrowserTimeUsageAdaptiveGroups": groups}]}}, "errors": None}).encode()
        assert headers.get("User-Agent") == sc.USER_AGENT
        for prefix in self.fail:
            if url.startswith(prefix):
                return 500, b'{"error": "boom ' + RC_KEY.encode() + b'"}'
        if url.startswith("https://api.run.cloud"):
            assert headers["Authorization"] == "Bearer " + RC_KEY
            path = url[len("https://api.run.cloud"):]
            if path == "/run-cloud/usage":
                return 200, json.dumps({"items": self.rc_usage}).encode()
            if path == "/run-cloud/ios?all=1":
                return 200, json.dumps(self.rc_ios).encode()
            if path == "/run-cloud/android?all=1":
                return 200, b"[]"
            if path == "/run-cloud/sandboxes":
                return 200, b'{"items": [], "nextCursor": null}'
        if url.startswith("https://api.browserbase.com"):
            assert headers["X-BB-API-Key"] == BB_KEY
            if url.endswith("/usage"):
                return 200, json.dumps({"browserMinutes": self.bb_minutes, "proxyBytes": 0}).encode()
            if url.endswith("/v1/sessions"):
                return 200, json.dumps([{"id": "b1", "status": "COMPLETED", "region": "us-west-2",
                                         "startedAt": iso(NOW - 700), "endedAt": iso(NOW - 100),
                                         "userMetadata": {"project": "dolphin-maps"}}]).encode()
        if url.startswith("https://api.github.com"):
            assert headers["Authorization"] == "Bearer " + GH_TOKEN
            q = dict(p.split("=") for p in url.split("?")[1].split("&"))
            day = "%s-%02d-%02d" % (q["year"], int(q["month"]), int(q["day"]))
            return 200, json.dumps({"usageItems": self.gh_items.get(day, [])}).encode()
        return 404, b"{}"


def cur_gz(rows):
    buf = io.StringIO()
    cols = ["line_item_usage_start_date", "line_item_usage_account_id", "line_item_usage_account_name",
            "line_item_product_code", "line_item_line_item_type", "line_item_usage_type", "line_item_resource_id",
            "line_item_unblended_cost", "line_item_usage_amount", "pricing_unit", "product_region_code", "resource_tags"]
    w = csv.DictWriter(buf, fieldnames=cols)
    w.writeheader()
    for r in rows:
        w.writerow(r)
    return gzip.compress(buf.getvalue().encode())


class Harness:
    def __init__(self, github=None, instances=None, exa=None):
        self.s3, self.api, self.cw = FakeS3(), FakeAPI(), FakeCW()
        self.sm = FakeSM({"run-cloud/api-key": json.dumps({"RUN_CLOUD_API_KEY": RC_KEY}),
                          "browserbase/credentials": json.dumps({"BROWSERBASE_API_KEY": BB_KEY, "BROWSERBASE_PROJECT_ID": "proj"}),
                          "spend-crawl/github": github,
                          "deepseek/api-key": json.dumps({"DEEPSEEK_API_KEY": DS_KEY}),
                          "scrapingdog/api-key": json.dumps({"SCRAPINGDOG_API_KEY": SD_KEY}),
                          "spend-crawl/exa": exa,
                          "cloudflare-observability-token": CF_TOKEN})
        self.ec2 = FakeEC2(instances if instances is not None else [
            instance("i-od", "nextjs-dev", "m7g.2xlarge", 6000),
            instance("i-pb", "pbox-colton", "r8g.8xlarge", 10, spot=True),
            instance("i-gone", "github-app-runner-dolphin-l", "c7i.8xlarge", 30, state="terminated", spot=True,
                     tags={"Repo": "dolphin-labs-hq/dolphin-labs", "JobId": "777"}, ended_min=5),
            instance("i-old", "parallel-box", "c8g.8xlarge", 500, state="terminated", spot=True, ended_min=120),
        ])
        self.out = io.StringIO()

    def run(self, now, event=None):
        deps = sc.Deps(s3=self.s3, sm=self.sm, cw=self.cw, pricing=FakePricing(), ec2=lambda r: self.ec2,
                       transport=self.api, now=lambda: now)
        with mock.patch.dict(sc.os.environ, ENV), contextlib.redirect_stdout(self.out):
            return sc.lambda_handler(event or {}, None, deps=deps)

    def state(self):
        return json.loads(self.s3.text(sc.STATE_KEY))

    def rollup(self):
        return json.loads(self.s3.text(sc.ROLLUP_KEY))

    def raw_rows(self):
        return [json.loads(l) for k in self.s3.objects if k.startswith("raw/") for l in self.s3.text(k).splitlines()]

    def everything_written(self):
        return self.out.getvalue() + "".join(self.s3.text(k) for k in self.s3.objects if not k.startswith("cur/"))


class CountersAndAttribution(unittest.TestCase):
    def test_first_crawl_is_a_baseline_then_deltas_are_shared_exactly(self):
        h = Harness()
        r1 = h.run(NOW - 900)
        self.assertEqual(r1["sources"]["run-cloud"], "ok")
        self.assertFalse([x for x in h.raw_rows() if x["source"] in ("run-cloud", "browserbase")],
                         "a first reading is a baseline, not spend")
        h.api.rc_usage = [{"meter": "simulator.ios", "seconds": 160, "costUsd": 1.30}]
        h.api.bb_minutes = 110
        h.s3.puts.clear()
        h.run(NOW)
        rows = [x for x in h.raw_rows() if x["source"] == "run-cloud" and x["crawl"] == sc.iso(NOW)]
        self.assertAlmostEqual(sum(r["usd"] for r in rows), 0.30, places=9)
        by_session = {r.get("session"): r for r in rows}
        self.assertEqual(set(by_session), {"s1", "s2"})
        s1 = by_session["s1"]
        self.assertEqual((s1["project"], s1["user"], s1["run"], s1["box"]),
                         ("dolphin-labs-hq/dolphin-labs", "ejc3", "42", "gww-xct-1"))
        self.assertEqual(s1["basis"], "billed")
        bb = [x for x in h.raw_rows() if x["source"] == "browserbase" and x["crawl"] == sc.iso(NOW)]
        self.assertAlmostEqual(sum(r["usd"] for r in bb), 10 * 0.002, places=9)
        self.assertEqual(bb[0]["project"], "dolphin-maps")
        self.assertEqual(bb[0]["basis"], "billed-quantity")

    def test_a_failed_source_keeps_its_window_so_recovery_attributes_the_whole_span(self):
        h = Harness()
        h.run(NOW - 1800)  # baseline
        h.api.rc_ios = [{"id": "old", "status": "released", "displayName": "ran-during-the-outage", "tags": {},
                         "createdAt": iso(NOW - 1700), "releasedAt": iso(NOW - 1000)}]
        h.api.rc_usage = [{"meter": "simulator.ios", "seconds": 160, "costUsd": 1.5}]
        h.api.fail = {"https://api.run.cloud"}
        with self.assertRaises(RuntimeError):
            h.run(NOW - 900)
        h.api.fail = set()
        out = h.run(NOW)
        rows = [x for x in h.raw_rows() if x["source"] == "run-cloud" and x["crawl"] == sc.iso(NOW)]
        self.assertEqual([(r.get("session"), round(r["usd"], 6), r["start"]) for r in rows], [("old", 0.5, NOW - 1800)])
        est = [x for x in h.raw_rows() if x["source"] == "aws-estimate" and x["crawl"] == sc.iso(NOW)]
        self.assertTrue(est and all(r["start"] >= NOW - 900 for r in est), "a source that succeeded does not replay")
        # The burn rate counts each source over its own window: $0.5 over 30 minutes is $1 an hour from run.cloud.
        self.assertGreaterEqual(out["burn"]["usd_per_hour"], 1.0 - 1e-9)

    def test_overflow_folds_keep_billing_categories(self):
        bucket = {}
        rows = [dict(service="S%d" % i, kind="", project="", user="", box="", account="", metered="other", usd=1.0)
                for i in range(61)]
        sc.merge_rows(bucket, "aws-cur", rows)
        got = bucket["aws-cur"]
        self.assertLessEqual(len(got), sc.ROWS_PER_BUCKET)
        self.assertEqual(sum(r["usd"] for r in got if r["metered"] == "time"), 0)
        self.assertAlmostEqual(sum(r["usd"] for r in got), 61.0)

    def test_a_counter_that_drops_was_reset_and_counts_from_zero(self):
        self.assertEqual(sc.counter_delta(5.0, 7.0), 2.0)
        self.assertEqual(sc.counter_delta(5.0, 1.5), 1.5)
        self.assertIsNone(sc.counter_delta(None, 1.0))

    def test_a_delta_with_no_session_in_the_window_is_kept_unattributed(self):
        h = Harness()
        h.run(NOW - 900)
        h.api.rc_ios = []
        h.api.rc_usage = [{"meter": "simulator.ios", "seconds": 160, "costUsd": 1.5}]
        h.run(NOW)
        rows = [x for x in h.raw_rows() if x["source"] == "run-cloud" and x["crawl"] == sc.iso(NOW)]
        self.assertEqual([(r["box"], round(r["usd"], 6)) for r in rows], [("(unattributed)", 0.5)])


class Secrets(unittest.TestCase):
    def test_no_key_token_or_viewer_url_is_ever_printed_or_stored(self):
        h = Harness(github=json.dumps({"owners": [{"name": "ejc3", "type": "user", "token": GH_TOKEN}]}))
        h.run(NOW - 900)
        h.api.rc_usage = [{"meter": "simulator.ios", "seconds": 160, "costUsd": 1.3}]
        h.api.fail = {"https://api.browserbase.com"}
        with self.assertRaises(RuntimeError) as err:
            h.run(NOW)
        text = h.everything_written() + str(err.exception)
        for secret in (RC_KEY, BB_KEY, GH_TOKEN, VIEWER_TOKEN):
            self.assertNotIn(secret, text)
        self.assertNotIn("?token=", text)

    def test_the_source_never_reads_the_session_url(self):
        src = (ROOT / "scripts" / "spend-crawl.py").read_text()
        self.assertNotRegex(src, r"""get\(["']url["']\)|\[["']url["']\]""")


class GitHub(unittest.TestCase):
    def test_unconfigured_is_not_an_error(self):
        h = Harness(github=None)
        out = h.run(NOW)
        self.assertEqual(out["sources"]["github"], "unconfigured")
        self.assertFalse([c for c in h.api.calls if "github" in c])

    def test_today_and_yesterday_are_replaced_with_net_amounts(self):
        h = Harness(github=json.dumps({"owners": [{"name": "dolphin-labs-hq", "type": "org", "token": GH_TOKEN}]}))
        today = sc.key_day(NOW)
        h.api.gh_items = {today: [{"date": today + "T00:00:00Z", "product": "actions", "sku": "Actions macOS 3-core",
                                   "quantity": 50, "unitType": "Minutes", "pricePerUnit": 0.08, "grossAmount": 4.0,
                                   "discountAmount": 1.0, "netAmount": 3.0, "repositoryName": "dolphin-labs-hq/dolphin-maps"}]}
        h.run(NOW - 900)
        h.run(NOW)  # the same day read again REPLACES it: no double count
        days = h.state()["days"][today]["github"]
        self.assertEqual(len(days), 1)
        self.assertEqual((days[0]["service"], days[0]["kind"], days[0]["project"], days[0]["usd"]),
                         ("GitHub Actions", "Actions macOS 3-core", "dolphin-labs-hq/dolphin-maps", 3.0))
        self.assertIn("org", [c for c in h.api.calls if "github" in c][0].replace("organizations", "org"))
        month = h.rollup()["views"]["month"]
        self.assertAlmostEqual(month["series"]["service"]["GitHub Actions"][-1], 3.0)

    def test_bad_configuration_fails_loudly(self):
        h = Harness(github=json.dumps({"owners": [{"name": "x/../y", "type": "org", "token": GH_TOKEN}]}))
        with self.assertRaises(RuntimeError):
            h.run(NOW)


class AwsEstimateAndExport(unittest.TestCase):
    def test_the_estimate_prices_what_ran_in_the_window_only(self):
        h = Harness()
        h.run(NOW - 900)
        h.run(NOW)
        est = {r["instance"]: r for r in h.raw_rows() if r["source"] == "aws-estimate" and r["crawl"] == sc.iso(NOW)}
        self.assertNotIn("i-old", est, "ended two hours ago: not in this window")
        self.assertAlmostEqual(est["i-od"]["usd"], 0.3808 / 4, places=6)
        self.assertEqual(est["i-od"]["basis"], "estimate")
        self.assertEqual((est["i-pb"]["kind"], est["i-pb"]["user"], est["i-pb"]["purchase"]), ("pbox", "colton", "spot"))
        self.assertAlmostEqual(est["i-pb"]["usd"], 1.0 * 600 / 3600, places=6)  # launched 10 minutes ago
        gone = est["i-gone"]
        self.assertEqual((gone["kind"], gone["project"], gone["run"]), ("runner-app", "dolphin-labs-hq/dolphin-labs", "777"))
        self.assertAlmostEqual(gone["seconds"], 600)  # from the window's start until it terminated 5 minutes ago

    def test_classifier(self):
        self.assertEqual(sc.classify_box("parallel-box-3", {"PboxOwner": "ejc3/55797c75"})[:2], ("pbox", "ejc3"))
        self.assertEqual(sc.classify_box("gbox-connor", {})[:2], ("gbox", "connor"))
        self.assertEqual(sc.classify_box("x", {"purpose": "fcvm-fleet-host"})[0], "fcvm-fleet-host")
        self.assertEqual(sc.classify_box("github-runner-arm64", {})[0], "runner-metal")
        self.assertEqual(sc.classify_box("", {}, "mac2-m4pro.metal")[0], "mac")

    def _deliver(self, h, period, rows):
        uri = "s3://%s/cur/spend-crawl/data/BILLING_PERIOD=%s/spend-crawl-00001.csv.gz" % (ENV["BUCKET"], period)
        h.s3.objects[uri.split("/", 3)[3]] = cur_gz(rows)
        h.s3.objects["cur/spend-crawl/metadata/BILLING_PERIOD=%s/Manifest.json" % period] = json.dumps({"dataFiles": [uri]}).encode()

    def test_the_export_replaces_the_estimate_where_it_has_settled_and_never_both(self):
        h = Harness()
        # A crawl eight hours ago leaves an estimate in an hour the export will later settle.
        h.run(sc.floor(NOW, 3600) - 8 * 3600 + 1800)
        out = h.run(NOW)
        self.assertEqual(out["sources"]["aws-cur"], "waiting")
        self.assertIn("aws-estimate", h.state()["hours"][sc.key_minute(sc.floor(NOW, 3600) - 8 * 3600)])
        period = datetime.datetime.fromtimestamp(NOW, UTC).strftime("%Y-%m")
        hour = lambda back: datetime.datetime.fromtimestamp(sc.floor(NOW, 3600) - back * 3600, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        tags = json.dumps({"user_name": "fcvm-metal-arm", "user_project": "fcvm"})
        self._deliver(h, period, [
            {"line_item_usage_start_date": hour(back), "line_item_usage_account_id": "123", "line_item_usage_account_name": "main",
             "line_item_product_code": "AmazonEC2", "line_item_line_item_type": "Usage", "line_item_usage_type": "USW1-SpotUsage:m8gd",
             "line_item_resource_id": "i-x", "line_item_unblended_cost": "2.0", "line_item_usage_amount": "1", "pricing_unit": "Hrs",
             "product_region_code": "us-west-1", "resource_tags": tags} for back in range(0, 12)
        ] + [{"line_item_usage_start_date": hour(8), "line_item_usage_account_id": "123", "line_item_usage_account_name": "main",
              "line_item_product_code": "AmazonS3", "line_item_line_item_type": "Usage", "line_item_usage_type": "TimedStorage-ByteHrs",
              "line_item_resource_id": "b", "line_item_unblended_cost": "0.5", "line_item_usage_amount": "1", "pricing_unit": "GB-Mo",
              "product_region_code": "us-west-1", "resource_tags": ""}])
        out = h.run(NOW + 900)
        self.assertEqual(out["sources"]["aws-cur"], "ok")
        st = h.state()
        self.assertEqual(st["cur_through"], sc.floor(NOW, 3600) - 6 * 3600)
        settled = sc.key_minute(sc.floor(NOW, 3600) - 8 * 3600)
        cur_rows = st["hours"][settled]["aws-cur"]
        ec2 = [r for r in cur_rows if r["metered"] == "time"]
        self.assertEqual((ec2[0]["box"], ec2[0]["project"], ec2[0]["account"], ec2[0]["usd"]), ("fcvm-metal-arm", "fcvm", "main", 2.0))
        self.assertTrue([r for r in cur_rows if r["metered"] == "other" and r["service"] == "AmazonS3"])
        # The current hour counts the estimate (not settled); a settled hour counts the export only.
        week = h.rollup()["views"]["week"]
        self.assertGreater(week["basis_estimate"][-1], 0)
        idx = 167 - 8
        self.assertEqual(week["basis_estimate"][idx], 0)
        self.assertAlmostEqual(week["total"][idx], 2.0)
        self.assertAlmostEqual(week["not_time_billed"][idx], 0.5)
        # A failed read records no fingerprint: the previous month read fine, this month's manifest is broken, and the
        # previous month is not marked read (its hours were not applied), so the next crawl reads it again.
        prev_period = sc._cur_periods(NOW)[0]
        manifest = "cur/spend-crawl/metadata/BILLING_PERIOD=%s/Manifest.json"
        h.s3.objects[manifest % prev_period] = json.dumps({"dataFiles": []}).encode()
        good = h.s3.objects[manifest % period]
        h.s3.objects[manifest % period] = b"not json"
        with self.assertRaises(RuntimeError):
            h.run(NOW + 1800)
        self.assertNotIn(prev_period, h.state()["cur"])
        h.s3.objects[manifest % period] = good
        h.run(NOW + 2700)
        self.assertIn(prev_period, h.state()["cur"])
        # An unchanged manifest is not read again.
        puts = len(h.s3.puts)
        with mock.patch.object(sc, "ingest_cur_file", side_effect=AssertionError("re-read")):
            h.run(NOW + 3600)
        self.assertGreater(len(h.s3.puts), puts)


class RollupAndRun(unittest.TestCase):
    def test_rollup_shape(self):
        h = Harness()
        h.run(NOW - 900)
        h.api.rc_usage = [{"meter": "simulator.ios", "seconds": 160, "costUsd": 1.3}]
        h.run(NOW)
        r = h.rollup()
        self.assertEqual(r["schema"], sc.ROLLUP_SCHEMA)
        self.assertEqual({k: v["points"] for k, v in r["views"].items()}, {"day": 96, "week": 168, "week_daily": 7, "month": 30})
        self.assertEqual({k: v["step"] for k, v in r["views"].items()}, {"day": "15m", "week": "1h", "week_daily": "1d", "month": "1d"})
        for v in r["views"].values():
            self.assertEqual(set(v["series"]), {"service", "project", "user", "kind"})
            for dim in v["series"].values():
                self.assertLessEqual(len(dim), sc.TOP_N + 1)
                for vals in dim.values():
                    self.assertEqual(len(vals), v["points"])
        self.assertGreater(r["views"]["day"]["series"]["service"]["run.cloud"][-1], 0)
        self.assertEqual(set(r["sources"]), {"run-cloud", "browserbase", "deepseek", "scrapingdog", "github", "exa", "cloudflare-browser-run", "aws-cur", "aws-estimate"})
        self.assertGreater(r["burn"]["usd_per_hour"], 0)
        self.assertIn("by_service", r["burn"])

    def test_a_failed_source_does_not_stop_the_others_and_fails_the_run(self):
        h = Harness()
        h.api.fail = {"https://api.run.cloud"}
        with self.assertRaises(RuntimeError):
            h.run(NOW)
        self.assertIn(sc.ROLLUP_KEY, h.s3.objects)
        self.assertEqual(h.cw.value("SourceUp", Source="run-cloud"), [0.0])
        self.assertEqual(h.cw.value("SourceUp", Source="aws-estimate"), [1.0])

    def test_dry_run_writes_nothing(self):
        h = Harness()
        out = h.run(NOW, {"dry_run": True})
        self.assertTrue(out["dry_run"])
        self.assertEqual(h.s3.puts, [])
        self.assertEqual(h.cw.data, [])

    def test_spread_and_window(self):
        parts = sc.spread(NOW - 1800, NOW)
        self.assertEqual(len(parts), 2)
        self.assertAlmostEqual(sum(f for _, f in parts), 1.0)
        h = Harness()
        h.run(NOW - 10 * 3600)
        out = h.run(NOW)
        self.assertEqual(out["window"][0], sc.iso(NOW - sc.MAX_WINDOW))


class Context:
    """A Lambda context with a fixed amount of time left."""

    def __init__(self, seconds):
        self.ms = seconds * 1000

    def get_remaining_time_in_millis(self):
        return self.ms


def fold_row(i, usd, metered="time"):
    return dict(service="S%d" % i, kind="", project="", user="", box="b%d" % i, account="", metered=metered, usd=usd)


class ReviewFindings(unittest.TestCase):
    def test_repeated_merges_past_the_cap_lose_no_money(self):
        bucket = {}
        total = 0.0

        def check():
            got = bucket["aws-estimate"]
            keys = [sc.dims_key(r) for r in got]
            self.assertEqual(len(keys), len(set(keys)), "every row has its own key")
            self.assertLessEqual(sum(1 for r in got if r["box"] == "(other)"), 1)
            self.assertNotIn("(other)", [r["box"] for r in got][:-1], "the fold is never ranked among the others")

        for round_ in range(3):
            rows = [fold_row(100 * round_ + i, 1.0 + i / 100.0) for i in range(70)]
            total += sum(r["usd"] for r in rows)
            sc.merge_rows(bucket, "aws-estimate", rows)
            check()
            for r in rows[:5]:  # and a few one at a time, as apply_result merges them
                sc.merge_rows(bucket, "aws-estimate", [dict(r, usd=0.5)])
                total += 0.5
                check()
        got = bucket["aws-estimate"]
        self.assertLessEqual(len(got), sc.ROWS_PER_BUCKET)
        self.assertEqual(sum(1 for r in got if r["box"] == "(other)"), 1)
        self.assertAlmostEqual(sum(r["usd"] for r in got), total, places=4)

    def test_the_manifest_is_found_under_either_documented_name(self):
        h = Harness()
        h.run(NOW - 900)
        period = datetime.datetime.fromtimestamp(NOW, UTC).strftime("%Y-%m")
        uri = "s3://%s/cur/spend-crawl/data/BILLING_PERIOD=%s/spend-crawl-00001.csv.gz" % (ENV["BUCKET"], period)
        h.s3.objects[uri.split("/", 3)[3]] = cur_gz([])
        h.s3.objects["cur/spend-crawl/metadata/BILLING_PERIOD=%s/spend-crawl-Manifest.json" % period] = json.dumps(
            {"dataFiles": [uri]}).encode()
        # A Manifest.json in a subdirectory (create-new mode's per-execution copy) is not the period's manifest.
        h.s3.objects["cur/spend-crawl/metadata/BILLING_PERIOD=%s/x-1/Manifest.json" % period] = b"not json"
        out = h.run(NOW)
        self.assertEqual(out["sources"]["aws-cur"], "ok")

    def test_export_rows_reach_raw_once_per_manifest_with_their_detail(self):
        h = Harness()
        h.run(NOW - 900)
        period = datetime.datetime.fromtimestamp(NOW, UTC).strftime("%Y-%m")
        hour = datetime.datetime.fromtimestamp(sc.floor(NOW, 3600) - 10 * 3600, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        line = {"line_item_usage_start_date": hour, "line_item_usage_account_id": "210987654321",
                "line_item_usage_account_name": "fleet", "line_item_product_code": "AmazonEC2",
                "line_item_line_item_type": "Usage", "line_item_usage_type": "USE1-SpotUsage:g4dn.metal",
                "line_item_resource_id": "i-0abc123", "line_item_unblended_cost": "1.25", "line_item_usage_amount": "1",
                "pricing_unit": "Hrs", "product_region_code": "us-east-1",
                "resource_tags": json.dumps({"user_name": "github-app-runner-dolphin-l", "user_repo": "dolphin-labs-hq/dolphin-labs",
                                             "user_job_id": "777"})}
        # Two lines of the same resource-hour fold into one raw row; storage stays per hour, service and region.
        storage = dict(line, line_item_product_code="AmazonS3", line_item_usage_type="TimedStorage-ByteHrs",
                       line_item_resource_id="bucket-a", pricing_unit="GB-Mo", line_item_unblended_cost="0.5", resource_tags="")
        uri = "s3://%s/cur/spend-crawl/data/BILLING_PERIOD=%s/spend-crawl-00001.csv.gz" % (ENV["BUCKET"], period)
        h.s3.objects[uri.split("/", 3)[3]] = cur_gz([line, dict(line, line_item_unblended_cost="0.75"), storage,
                                                     dict(storage, line_item_resource_id="bucket-b")])
        h.s3.objects["cur/spend-crawl/metadata/BILLING_PERIOD=%s/Manifest.json" % period] = json.dumps({"dataFiles": [uri]}).encode()
        h.run(NOW)
        cur = [r for r in h.raw_rows() if r["source"] == "aws-cur"]
        ec2 = [r for r in cur if r["service"] == "AmazonEC2"]
        self.assertEqual(len(ec2), 1)
        self.assertEqual((ec2[0]["run"], ec2[0]["region"], ec2[0]["resource"], ec2[0]["usage_type"], ec2[0]["usd"]),
                         ("777", "us-east-1", "i-0abc123", "USE1-SpotUsage:g4dn.metal", 2.0))
        self.assertEqual((ec2[0]["project"], ec2[0]["kind"], ec2[0]["account"], ec2[0]["basis"], ec2[0]["cur_period"]),
                         ("dolphin-labs-hq/dolphin-labs", "runner-app", "fleet", "billed", period))
        s3_rows = [r for r in cur if r["service"] == "AmazonS3"]
        self.assertEqual([(r["metered"], r.get("resource", ""), r["usd"]) for r in s3_rows], [("other", "", 1.0)])
        # The same manifest again: nothing more for aws-cur in raw/.
        h.run(NOW + 900)
        self.assertEqual(len([r for r in h.raw_rows() if r["source"] == "aws-cur"]), len(cur))

    def test_an_export_that_never_arrives_fails_after_48_hours(self):
        h = Harness()
        self.assertEqual(h.run(NOW - 49 * 3600)["sources"]["aws-cur"], "waiting")
        self.assertEqual(h.run(NOW - 3 * 3600)["sources"]["aws-cur"], "waiting")  # 46 hours: still waiting
        self.assertEqual(h.cw.value("SourceUp", Source="aws-cur"), [1.0, 1.0])
        h.cw.data.clear()
        with self.assertRaises(RuntimeError) as err:
            h.run(NOW)
        self.assertIn("no manifest in 49 hours", str(err.exception))
        self.assertEqual(h.cw.value("SourceUp", Source="aws-cur"), [0.0])

    def test_a_slow_export_read_stops_in_time_and_everything_else_is_written(self):
        h = Harness()
        h.run(NOW - 900)
        period = datetime.datetime.fromtimestamp(NOW, UTC).strftime("%Y-%m")
        uri = "s3://%s/cur/spend-crawl/data/BILLING_PERIOD=%s/spend-crawl-00001.csv.gz" % (ENV["BUCKET"], period)
        h.s3.objects[uri.split("/", 3)[3]] = cur_gz([])
        h.s3.objects["cur/spend-crawl/metadata/BILLING_PERIOD=%s/Manifest.json" % period] = json.dumps({"dataFiles": [uri]}).encode()
        deps = sc.Deps(s3=h.s3, sm=h.sm, cw=h.cw, pricing=FakePricing(), ec2=lambda r: h.ec2, transport=h.api, now=lambda: NOW)
        with mock.patch.dict(sc.os.environ, ENV), contextlib.redirect_stdout(h.out), self.assertRaises(RuntimeError) as err:
            sc.lambda_handler({}, Context(60), deps=deps)
        self.assertIn("export read stopped", str(err.exception))
        self.assertNotIn(period, h.state()["cur"], "no fingerprint: the next crawl reads it again")
        self.assertTrue([r for r in h.raw_rows() if r["source"] == "aws-estimate" and r["crawl"] == sc.iso(NOW)])
        self.assertEqual(h.state()["last_end"], NOW)

    def test_a_released_session_with_no_release_time_takes_no_share(self):
        h = Harness()
        h.run(NOW - 900)
        h.api.rc_ios = [{"id": "ancient", "status": "released", "displayName": "old", "tags": {}, "createdAt": iso(NOW - 86400)},
                        {"id": "now", "status": "active", "displayName": "live", "tags": {}, "createdAt": iso(NOW - 600)}]
        h.api.rc_usage = [{"meter": "simulator.ios", "seconds": 160, "costUsd": 1.2}]
        h.run(NOW)
        rows = [x for x in h.raw_rows() if x["source"] == "run-cloud" and x["crawl"] == sc.iso(NOW)]
        self.assertEqual([(r.get("session"), round(r["usd"], 6)) for r in rows], [("now", 0.2)])

    def test_a_meter_missing_for_one_crawl_keeps_its_reading(self):
        h = Harness()
        h.run(NOW - 1800)
        h.api.rc_usage = []
        h.run(NOW - 900)
        h.api.rc_usage = [{"meter": "simulator.ios", "seconds": 160, "costUsd": 1.4}]
        h.run(NOW)
        rows = [x for x in h.raw_rows() if x["source"] == "run-cloud" and x["crawl"] == sc.iso(NOW)]
        self.assertAlmostEqual(sum(r["usd"] for r in rows), 0.4, places=9)

    def test_a_run_cloud_drop_is_an_anomaly_not_a_reset(self):
        h = Harness()
        h.run(NOW - 900)
        h.api.rc_usage = [{"meter": "simulator.ios", "seconds": 10, "costUsd": 0.3}]
        out = h.run(NOW)
        self.assertFalse([x for x in h.raw_rows() if x["source"] == "run-cloud" and x["crawl"] == sc.iso(NOW)])
        self.assertIn("dropped", h.rollup()["sources"]["run-cloud"]["detail"])
        self.assertEqual(out["sources"]["run-cloud"], "ok")
        self.assertEqual(sc.counter_delta(5.0, 1.5, resets=False), 0.0)

    def test_an_aws_error_reports_its_code_never_its_message(self):
        class ClientError(Exception):
            response = {"Error": {"Code": "AccessDenied"}}
        exc = ClientError("User: arn:aws:sts::123456789012:assumed-role/spend-crawl/x is not authorized")
        self.assertEqual(sc.error_detail(exc), "ClientError AccessDenied")

    def test_github_rereads_three_days(self):
        h = Harness(github=json.dumps({"owners": [{"name": "ejc3", "type": "user", "token": GH_TOKEN}]}))
        h.run(NOW)
        self.assertEqual(len([c for c in h.api.calls if "billing/usage" in c]), 3)

    def test_the_secrets_registry_does_not_grow_across_invocations(self):
        h = Harness()
        h.run(NOW - 900)
        size = len(sc._SECRETS)
        h.run(NOW)
        self.assertEqual(len(sc._SECRETS), size)

    def test_the_rollup_explains_the_step_at_the_billed_boundary(self):
        h = Harness()
        h.run(NOW)
        self.assertIn("this account's EC2 instances only", h.rollup()["aws_note"])


class FetcherSources(unittest.TestCase):
    def rows(self, h, source, at):
        return [r for r in h.raw_rows() if r["source"] == source and r["crawl"] == sc.iso(at)]

    def test_deepseek_counts_a_balance_drop_and_never_a_top_up(self):
        h = Harness()
        h.run(NOW - 1800)  # baseline 50.00
        h.api.ds_balance = "48.50"
        h.run(NOW - 900)
        self.assertEqual([(r["service"], r["basis"], round(r["usd"], 6)) for r in self.rows(h, "deepseek", NOW - 900)],
                         [("DeepSeek", "billed", 1.5)])
        h.api.ds_balance = "100.00"  # a top-up
        h.run(NOW)
        self.assertEqual(self.rows(h, "deepseek", NOW), [])
        self.assertIn("top-up", h.rollup()["sources"]["deepseek"]["detail"])
        h.api.ds_balance = "99.75"   # spend from the new baseline
        h.run(NOW + 900)
        self.assertAlmostEqual(sum(r["usd"] for r in self.rows(h, "deepseek", NOW + 900)), 0.25)

    def test_scrapingdog_prices_credits_and_counts_a_new_period_from_zero(self):
        h = Harness()
        h.run(NOW - 1800)  # baseline 1,000 credits used
        h.api.sd_used = 3000
        h.run(NOW - 900)
        r = self.rows(h, "scrapingdog", NOW - 900)
        self.assertEqual([(x["basis"], x["quantity"], round(x["usd"], 6)) for x in r], [("billed-quantity", 2000.0, 0.18)])
        h.api.sd_used = 500  # the monthly credit period restarted
        h.run(NOW)
        self.assertAlmostEqual(sum(x["usd"] for x in self.rows(h, "scrapingdog", NOW)), 500 * 0.00009)
        self.assertIn("new credit period", h.rollup()["sources"]["scrapingdog"]["detail"])

    def test_a_failing_provider_is_down_alone_and_its_key_never_leaks(self):
        h = Harness(exa=json.dumps({"service_key": EXA_KEY, "api_keys": [{"id": "k1", "name": "news"}]}))
        h.run(NOW - 900)
        h.api.fail = {"https://api.scrapingdog.com", "https://api.deepseek.com"}
        h.api.sd_used = 5000
        with self.assertRaises(RuntimeError) as err:
            h.run(NOW)
        self.assertEqual(h.cw.value("SourceUp", Source="scrapingdog")[-1], 0.0)
        self.assertEqual(h.cw.value("SourceUp", Source="deepseek")[-1], 0.0)
        self.assertEqual(h.cw.value("SourceUp", Source="run-cloud")[-1], 1.0)
        self.assertEqual(h.rollup()["sources"]["scrapingdog"]["status"], "error")
        self.assertEqual(h.rollup()["sources"]["browserbase"]["status"], "ok")
        # The missed credits are counted when it recovers: its counter was not advanced.
        h.api.fail = set()
        h.run(NOW + 900)
        self.assertAlmostEqual(sum(x["usd"] for x in self.rows(h, "scrapingdog", NOW + 900)), 4000 * 0.00009)
        text = h.everything_written() + str(err.exception)
        for secret in (DS_KEY, SD_KEY, EXA_KEY, CF_TOKEN, "owner@example.com"):
            self.assertNotIn(secret, text)

    def test_exa_is_inert_until_configured_then_replaces_days_per_key(self):
        h = Harness()
        self.assertEqual(h.run(NOW)["sources"]["exa"], "unconfigured")
        self.assertFalse([c for c in h.api.calls if c.startswith(sc.EXA_ADMIN)])
        h = Harness(exa=json.dumps({"service_key": EXA_KEY, "api_keys": [{"id": "k1", "name": "news-pass"}, {"id": "k2"}]}))
        today = sc.key_day(NOW)
        h.api.exa_cost = {("k1", today): 1.25, ("k2", today): 0.5}
        h.run(NOW - 900)
        h.api.exa_cost[("k1", today)] = 1.5  # later in the day: replaced, not added
        h.run(NOW)
        days = {(r["project"], r["usd"]) for r in h.state()["days"][today]["exa"]}
        self.assertEqual(days, {("news-pass", 1.5), ("k2", 0.5)})
        self.assertEqual(len([c for c in h.api.calls if c.startswith(sc.EXA_ADMIN)]), 2 * 3 * 2)

    def test_cloudflare_browser_time_replaces_hours_and_spreads_into_quarters(self):
        h = Harness()
        hour = sc.floor(NOW, 3600) - 3600
        h.api.cf_hours = [(hour, 1800000, 12)]  # half an hour of browser time
        h.run(NOW - 900)
        h.run(NOW)  # the same hours read again: replaced, not added
        rows = h.state()["hours"][sc.key_minute(hour)]["cloudflare-browser-run"]
        self.assertEqual([(r["service"], round(r["usd"], 6)) for r in rows], [("Cloudflare Browser Run", 0.045)])
        post = h.api.posts[-1]
        self.assertEqual(post["variables"]["account"], "acct123")
        self.assertIn("browserRenderingBrowserTimeUsageAdaptiveGroups", post["query"])
        day = h.rollup()["views"]["day"]["series"]["service"]["Cloudflare Browser Run"]
        self.assertAlmostEqual(sum(day), 0.045, places=3)  # each quarter is rounded to 4 places
        self.assertEqual(sum(1 for v in day if v), 4, "an hour spread over its four quarters")

    def test_cloudflare_graphql_errors_make_the_source_down_with_codes_only(self):
        h = Harness()
        h.api.cf_errors = [{"message": "not authorized for " + CF_TOKEN, "extensions": {"code": "authz"}}]
        with self.assertRaises(RuntimeError):
            h.run(NOW)
        detail = h.rollup()["sources"]["cloudflare-browser-run"]["detail"]
        self.assertIn("authz", detail)
        self.assertNotIn("not authorized", detail)
        self.assertNotIn(CF_TOKEN, h.everything_written())


class Terraform(unittest.TestCase):
    def test_schedule_concurrency_and_runtime(self):
        self.assertIn('schedule_expression = "rate(15 minutes)"', TF)
        self.assertIn("reserved_concurrent_executions = 1", TF)
        self.assertIn('runtime          = "python3.12"', TF)
        self.assertNotIn("AWSLambdaBasicExecutionRole", TF.split("No AWSLambdaBasicExecutionRole")[1])

    def test_alarms(self):
        errors = TF.split('resource "aws_cloudwatch_metric_alarm" "spend_crawl_errors"')[1].split("\n}\n")[0]
        self.assertIn("period              = 1800", errors)
        self.assertIn("threshold           = 2", errors)
        self.assertIn("aws_sns_topic.cost_alerts.arn", errors)
        idle = TF.split('resource "aws_cloudwatch_metric_alarm" "spend_crawl_not_running"')[1].split("\n}\n")[0]
        self.assertIn("period              = 900", idle)
        self.assertIn("evaluation_periods  = 3", idle)
        self.assertIn('treat_missing_data  = "breaching"', idle)

    def test_least_privilege(self):
        policy = TF.split('resource "aws_iam_role_policy" "spend_crawl"')[1].split("\n}\n")[0]
        self.assertIn('"cloudwatch:namespace" = local.spend_crawl_namespace', policy)
        self.assertIn('"aws:RequestedRegion" = local.spend_crawl_regions', policy)
        self.assertNotRegex(policy, r'Action\s*=\s*"s3:\*"')
        self.assertNotIn("DeleteObject", policy)
        reader = TF.split('resource "aws_iam_user_policy" "claw_master_dashboard_spend"')[1].split("\n}\n")[0]
        self.assertIn('/rollup/latest.json"', reader)
        self.assertEqual(reader.count("Resource"), 1)

    def test_every_secret_policy_names_the_crawler(self):
        self.assertRegex(AI_TF, r"run_cloud_api_key_readers = concat\([^\n]*aws_iam_role\.spend_crawl\.arn")
        bb = AI_TF.split('resource "aws_secretsmanager_secret_policy" "browserbase"')[1].split("\n}\n")[0]
        self.assertIn("aws_iam_role.spend_crawl.arn", bb)
        self.assertNotRegex(AI_TF, r"browserbase_readers\s*=\s*\[[^\]]*spend_crawl", "only the Browserbase secret, not the search keys")
        gh = TF.split('resource "aws_secretsmanager_secret_policy" "spend_crawl_github"')[1].split("\n}\n")[0]
        self.assertIn("aws_iam_role.spend_crawl.arn", gh)

    def test_the_fetcher_keys_are_read_by_exact_arn_and_admit_the_crawler_alone(self):
        policy = TF.split('resource "aws_iam_role_policy" "spend_crawl"')[1].split("\n}\n")[0]
        for ref in ("aws_secretsmanager_secret.spend_crawl_exa.arn", "aws_secretsmanager_secret.cloudflare_observability_token.arn",
                    "aws_secretsmanager_secret.search_fetch_api_key[k].arn for k in local.spend_crawl_search_keys"):
            self.assertIn(ref.split(" for ")[0], policy)
        self.assertIn('spend_crawl_search_keys = ["deepseek", "scrapingdog"]', TF)
        search = AI_TF.split('resource "aws_secretsmanager_secret_policy" "search_fetch_api_key"')[1].split("\n}\n")[0]
        self.assertIn("contains(local.spend_crawl_search_keys, each.key) ? [aws_iam_role.spend_crawl.arn] : []", search)
        self.assertNotRegex(AI_TF, r"search_fetch_api_key_readers\s*=\s*[^\n]*spend_crawl")
        cf = (ROOT / "cloudflare-observability.tf").read_text()
        pol = cf.split('resource "aws_secretsmanager_secret_policy" "cloudflare_observability_token"')[1].split("\n}\n")[0]
        self.assertIn(
            "concat(local.games_mp_admin_principals, local.cloudflare_observability_readers, [aws_iam_role.spend_crawl.arn, aws_iam_role.dolphin_speed_analytics.arn])",
            pol,
        )
        self.assertNotRegex(cf, r"cloudflare_observability_readers\s*=\s*\[[^\]]*spend_crawl")
        exa = TF.split('resource "aws_secretsmanager_secret_policy" "spend_crawl_exa"')[1].split("\n}\n")[0]
        self.assertIn("concat(local.games_mp_admin_principals, [aws_iam_role.spend_crawl.arn])", exa)
        self.assertNotIn("cloudflare_account_token.browser_run", TF, "never the Browser Run write token")

    def test_the_export_may_write_the_bucket_only_for_this_accounts_exports(self):
        # AWS's documented Data Exports policy; a prefix-narrowed resource failed CreateExport's bucket validation.
        stmt = TF.split('Sid       = "DataExportsWritesTheExport"')[1].split("      },")[0]
        self.assertIn('Principal = { Service = "bcm-data-exports.amazonaws.com" }', stmt)
        self.assertIn('Action    = ["s3:PutObject", "s3:GetBucketPolicy"]', stmt)
        self.assertIn('Resource  = [aws_s3_bucket.spend_crawl.arn, "${aws_s3_bucket.spend_crawl.arn}/*"]', stmt)
        self.assertIn('"aws:SourceArn" = "arn:aws:bcm-data-exports:us-east-1:${data.aws_caller_identity.current.account_id}:export/*"', stmt)
        self.assertIn('"aws:SourceAccount" = data.aws_caller_identity.current.account_id', stmt)
        self.assertNotIn("Delete", stmt)

    def test_the_export_and_tags(self):
        export = TF.split('resource "aws_bcmdataexports_export" "spend_crawl"')[1].split("\n}\n")[0]
        self.assertIn("provider = aws.dr", export)
        for col in ("line_item_usage_start_date", "line_item_unblended_cost", "pricing_unit", "resource_tags",
                    "line_item_line_item_type", "line_item_product_code", "line_item_usage_account_name"):
            self.assertIn(col, export)
        self.assertIn('format      = "TEXT_OR_CSV"', export)
        self.assertIn('TIME_GRANULARITY                      = "HOURLY"', export)
        self.assertIn('INCLUDE_RESOURCES                     = "TRUE"', export)
        for tag in ("Name", "PboxOwner", "PboxLaunchedBy", "Repo", "JobId"):
            self.assertIn('"%s"' % tag, TF.split("spend_crawl_cost_tags")[1].split("\n")[0])

    def test_wired_into_ci(self):
        self.assertIn("python3 -S -B scripts/test-spend-crawl.py", WORKFLOW)


if __name__ == "__main__":
    unittest.main(buffer=True)
