#!/usr/bin/env python3
"""family-prod-change-watch.tf and scripts/family-prod-change-watch.py: off unless switched on; every write to what is
watched is told once on each channel, a release's own calls alone are left out, and a run that could not look raises."""
import contextlib
import importlib.util
import io
import json
import os
import re
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "family-prod-change-watch.tf").read_text()
spec = importlib.util.spec_from_file_location("watch", ROOT / "scripts/family-prod-change-watch.py")
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)

ACCOUNT, ZONE, OTHER_ZONE = "a" * 32, "b" * 32, "c" * 32
RELEASE, OTHER, SITE_RELEASE = "d" * 32, "e" * 32, "f" * 32
WATCHED = {"workers": {"family-identity", "family-web"}, "zones": {ZONE}, "tunnels": set(), "buckets": set(),
           "namespaces": set(), "every": False}
TOKENS = {"family-identity": RELEASE, "family-web": SITE_RELEASE}


def entry(method="PUT", path="workers/scripts/family-identity", token=OTHER, context="api_token", uri=None, id="1", **more):
    uri = f"/accounts/{ACCOUNT}/{path}" if uri is None else uri
    return {"id": id, "raw": {"method": method, "uri": uri}, "action": {"type": "update", "result": "success",
            "time": "2026-01-01T12:01:02Z"}, "actor": {"context": context, "token_id": token, "email": "a@example.com"}, **more}


def area(e, **watched):
    return watch.judge(e, {**WATCHED, **watched})


class Judging(unittest.TestCase):
    def test_everything_under_a_watched_workers_name(self):
        for rest in ("", "/versions", "/deployments", "/settings", "/secrets/NAME", "/subdomain", "/schedules", "/tails", "/tails/x"):
            for method in ("PUT", "POST", "PATCH", "DELETE"):
                self.assertEqual(area(entry(method, "workers/scripts/family-identity" + rest)), "Worker family-identity", (method, rest))
        for path in ("workers/services/family-web/environments/production", "workers/workers/family-web/versions"):
            self.assertEqual(area(entry("POST", path)), "Worker family-web", path)
        self.assertEqual(area(entry(uri=f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}/workers/scripts/family-identity?x=1")),
                         "Worker family-identity")

    def test_reads_and_what_is_not_watched(self):
        for method in ("GET", "HEAD", "OPTIONS", "get"):
            self.assertIsNone(area(entry(method)), method)
        self.assertIsNone(area({"action": {"type": "view"}, "raw": {"uri": entry()["raw"]["uri"]}}))
        for path in ("workers/scripts/other", "workers/services/other", "workers/assets/upload", "workers/account-settings",
                     "workers/dispatch/namespaces/n/scripts/family-identity", "workers/observability/telemetry/query",
                     "d1/database/x", "storage/kv/namespaces/x", "pages/projects", "images/v1", "stream", "ai/run/m"):
            self.assertIsNone(area(entry("POST", path)), path)

    def test_the_account_the_names_and_access(self):
        for path in ("access/apps", "access/policies/x", "access/groups/x", "access/service_tokens/x/rotate",
                     "access/identity_providers", "access/organizations", "members", "roles/x", "tokens", "tokens/x/value",
                     "sso_connectors", "logpush/jobs", "logs/audit/x", "cfd_tunnel/x/configurations", "rulesets/x",
                     "rules/lists", "email/routing/addresses", "mtls_certificates", "load_balancers/pools", "registrar/domains/x",
                     "workers/domains", "workers/subdomain", "workers/durable_objects/namespaces/n/query",
                     "workers/observability/telemetry/live-tail", "workers/observability/destinations", "workers/workers",
                     f"workers/workers/{'f' * 32}/versions", "workers/scripts", "workers/new-thing", "r2/buckets",
                     "r2/buckets/any/domains/custom", "r2/temp-access-credentials"):
            self.assertIsNotNone(area(entry("POST", path)), path)
        self.assertIsNotNone(area(entry("PATCH", uri=f"/accounts/{ACCOUNT}")))
        self.assertIsNotNone(area(entry("POST", uri="/certificates")))

    def test_a_part_that_is_not_known_cannot_be_placed(self):
        self.assertEqual(area(entry("POST", "a-made-up-part/x")), watch.UNPLACED)
        for uri in ("/user/tokens", "/memberships/x", "/accounts-of-another-shape"):
            self.assertEqual(area(entry("POST", uri=uri)), watch.UNPLACED, uri)

    def test_a_read_of_a_production_tunnels_token_counts(self):
        read = entry("GET", "cfd_tunnel/mine/token", RELEASE)
        self.assertEqual(area(read, tunnels={"mine"}), "tunnels")
        self.assertIsNone(area(read))
        self.assertIsNone(area(read, tunnels={"other"}))
        self.assertIsNone(area(entry("GET", "cfd_tunnel/mine"), tunnels={"mine"}))
        watched = {**WATCHED, "tunnels": {"mine"}}
        self.assertEqual(len(watch.counted([read], watched, TOKENS, OTHER)), 1)
        self.assertEqual(watch.counted([read], watched, TOKENS, RELEASE), [])
        self.assertEqual(len(watch.counted([entry("DELETE", "cfd_tunnel/mine", RELEASE)], watched, {}, RELEASE)), 1)

    def test_named_stores_and_tunnels_narrow(self):
        for name, path in (("buckets", "r2/buckets/{}/cors"), ("tunnels", "cfd_tunnel/{}"),
                           ("namespaces", "workers/durable_objects/namespaces/{}/query")):
            self.assertIsNotNone(area(entry("POST", path.format("mine")), **{name: {"mine"}}), name)
            self.assertIsNone(area(entry("POST", path.format("theirs")), **{name: {"mine"}}), name)
        self.assertIsNotNone(area(entry("POST", "cfd_tunnel"), tunnels={"mine"}))
        self.assertIsNotNone(area(entry("POST", "r2/buckets"), buckets={"mine"}))

        self.assertIsNotNone(area(entry("POST", "teamnet/routes"), tunnels={"mine"}))

    def test_every_write_in_a_watched_zone(self):
        for rest in ("dns_records", "workers/routes", "rulesets", "settings/ssl", "snippets/x", "zaraz/config",
                     "email/routing", "pagerules", "access/apps", "ssl/certificate_packs"):
            self.assertEqual(area(entry("POST", uri=f"/zones/{ZONE}/{rest}")), watch.ZONE, rest)
            self.assertIsNone(area(entry("POST", uri=f"/zones/{OTHER_ZONE}/{rest}")), rest)
        self.assertEqual(area(entry("DELETE", uri=f"/zones/{ZONE}")), watch.ZONE)
        self.assertEqual(area(entry("POST", uri="/zones")), watch.ZONE)
        self.assertEqual(area(entry("POST", "d1/x", zone={"id": ZONE})), watch.ZONE)

    def test_what_cannot_be_placed_counts(self):
        for e in ({"action": {"type": "update"}}, {"raw": {}}, {"raw": "x"}, {"raw": {"method": 7}}, "not an entry", None,
                  {"raw": {"method": "PUT"}, "resource": {"product": "members"}}):
            self.assertEqual(area(e), watch.UNPLACED, e)
        self.assertEqual(area({"zone": {"id": ZONE}}), watch.ZONE)
        self.assertIsNone(area({"zone": {"id": OTHER_ZONE}}))

    def test_an_account_of_its_own_counts_every_write(self):
        self.assertEqual(area(entry("POST", "d1/database/x"), every=True), "the account")
        self.assertIsNone(area(entry("GET", "d1/database/x"), every=True))

    def test_only_a_releases_own_calls_are_left_out(self):
        def left_out(e, tokens=TOKENS):
            return watch.release_call(e, tokens)
        for method, rest in (("PUT", ""), ("POST", "/versions"), ("POST", "/deployments"), ("POST", "/assets-upload-session")):
            self.assertTrue(left_out(entry(method, "workers/scripts/family-identity" + rest, RELEASE)), rest)
        self.assertTrue(left_out(entry("POST", "workers/assets/upload", RELEASE)))
        for method, path in (("PUT", "workers/scripts/family-identity/secrets"), ("PATCH", "workers/scripts/family-identity/settings"),
                             ("POST", "workers/scripts/family-identity/tails"), ("DELETE", "workers/scripts/family-identity"),
                             ("PUT", "workers/scripts/family-web"), ("PUT", "workers/domains"), ("POST", "access/apps")):
            self.assertFalse(left_out(entry(method, path, RELEASE)), (method, path))
        self.assertFalse(left_out(entry(token=OTHER)))
        self.assertFalse(left_out(entry(token=RELEASE, context="dash")))
        self.assertFalse(left_out(entry(token=RELEASE), {}))
        self.assertFalse(left_out(entry(token=None), {}))
        self.assertEqual(len(watch.counted([entry(token=RELEASE), entry(token=OTHER)], WATCHED, TOKENS)), 1)


PROD = {"hosts": {"api.example.com"}, "apps": {"app"}, "policies": {"policy"}, "groups": {"group"}}
NO_LISTS = {"hosts": set(), "apps": set(), "policies": set(), "groups": set()}


def zone_entry(method, rest, **body):
    return entry(method, uri=f"/zones/{ZONE}/{rest}", resource={"request": body} if body else {})


class Telling(unittest.TestCase):
    def later(self, e, prod=PROD, where=watch.ZONE):
        return watch.not_productions(e, where, prod)

    def test_what_shows_that_it_is_not_productions_waits_for_the_day(self):
        for e in (zone_entry("POST", "dns_records", name="preview.example.com"),
                  zone_entry("POST", "workers/routes", pattern="preview.example.com/*"),
                  entry("POST", "access/apps", resource={"request": {"domain": "preview.example.com"}})):
            self.assertTrue(self.later(e), e)
            self.assertFalse(self.later(e, NO_LISTS), e)
        for path in ("access/policies/x", "access/groups/x", "access/apps/x/policies/y"):
            self.assertTrue(self.later(entry("PUT", path), where="Access"), path)
            self.assertFalse(self.later(entry("PUT", path), NO_LISTS, "Access"), path)

    def test_a_name_under_or_above_productions_is_productions_and_one_beside_is_not(self):
        def made(name):
            return self.later(zone_entry("POST", "dns_records", name=name))
        self.assertFalse(made("deeper.api.example.com"), "under")
        self.assertFalse(made("example.com"), "above")
        self.assertTrue(made("other.example.com"), "beside")
        self.assertTrue(made("otherapi.example.com"), "beside")

    def test_names_with_and_without_their_zone(self):
        def made(name, *more):
            prod = {**PROD, "hosts": {"api.example.com", *more}}
            return self.later(zone_entry("POST", "dns_records", name=name), prod)
        for name in ("_acme-challenge.api", "x.api", "x.api.example", "x.api.example.com", "api", "api.example",
                     "api.example.com", "example.com"):
            self.assertFalse(made(name), name)
            self.assertFalse(made(name, "example.com"), name)
        for name in ("preview", "preview.example.com", "pi.example.com", "otherapi", "_acme-challenge.preview", "api.other.com"):
            self.assertTrue(made(name), name)
            self.assertTrue(made(name, "example.com"), name)

    def test_a_change_to_an_application_waits_only_with_another_name(self):
        def app(method, **body):
            return self.later(entry(method, "access/apps/x", resource={"request": body} if body else {}), where="Access")
        for method in ("PUT", "PATCH", "POST"):
            self.assertFalse(app(method), method)
            self.assertFalse(app(method, name="no hostname"), method)
            self.assertTrue(app(method, domain="preview.example.com"), method)
            self.assertFalse(app(method, domain="api.example.com"), method)
        self.assertTrue(app("DELETE"))
        self.assertFalse(self.later(entry("DELETE", "access/apps/app"), where="Access"))
        self.assertFalse(self.later(entry("DELETE", "access/apps/x"), NO_LISTS, "Access"))

    def test_what_names_production_or_does_not_show_is_told_at_once(self):
        for e in (zone_entry("POST", "dns_records", name="api.example.com"), zone_entry("POST", "dns_records", name="api"),
                  zone_entry("POST", "dns_records", name="*.example.com"), zone_entry("POST", "workers/routes", pattern="*.example.com/*"),
                  zone_entry("POST", "dns_records"), zone_entry("DELETE", "dns_records/x"),
                  zone_entry("PUT", "dns_records/x", name="preview.example.com"), zone_entry("POST", "rulesets", name="preview"),
                  zone_entry("PATCH", "settings/ssl"), zone_entry("PUT", "dns_records", name="preview.example.com")):
            self.assertFalse(self.later(e), e)
        for path in ("access/apps/app", "access/policies/policy", "access/groups/group", "access/apps/x/policies/policy",
                     "access/service_tokens/x", "access/identity_providers", "access/organizations", "access/policies", "access/groups"):
            self.assertFalse(self.later(entry("PUT", path), where="Access"), path)
        wide = entry("PUT", "access/apps/x", resource={"response": {"self_hosted_domains": ["*.example.com/path"]}})
        self.assertFalse(self.later(wide, where="Access"))
        self.assertFalse(self.later(entry("PUT", "access/apps/x"), where="Worker family-identity"))
        for bad in ("@", "api.example.com:443/admin", "https://api.example.com:443/*",
                    "api.example.com?foo=1", "api.example.com#frag", " api.example.com ",
                    "/admin", "https://", "api.example.com/a//b"):
            self.assertFalse(self.later(zone_entry("POST", "dns_records", name=bad)), bad)
        for bad_domain in ("/admin", "https://", "api.example.com:443/path", "api.example.com?x=1"):
            e = entry("PUT", "access/apps/x", resource={"request": {"domain": bad_domain}})
            self.assertFalse(self.later(e, where="Access"), bad_domain)


class Response(io.BytesIO):
    def __enter__(self):
        return self


def pages(*bodies):
    seen = []

    def opener(request, timeout):
        seen.append(request)
        body = bodies[min(len(seen), len(bodies)) - 1]
        if isinstance(body, Exception):
            raise body
        return Response(json.dumps(body).encode())

    return opener, seen


def page(entries, cursor=None):
    return {"success": True, "result": entries, "result_info": {"cursor": cursor} if cursor else {}}


class Taken(Exception):
    response = {"Error": {"Code": "ConditionalCheckFailedException"}}


class Table:
    def __init__(self):
        self.items = {}

    def get_item(self, Key, **_):
        item = self.items.get(Key["id"]["S"])
        return {} if item is None else {"Item": item}

    def put_item(self, Item, ConditionExpression=None, ExpressionAttributeValues=None, **_):
        old = self.items.get(Item["id"]["S"])
        if ConditionExpression is not None:
            assert ConditionExpression == "attribute_not_exists(id) OR held < :now"
            now = int(ExpressionAttributeValues[":now"]["N"])
            if old is not None and not ("held" in old and int(old["held"]["N"]) < now):
                raise Taken()
        self.items[Item["id"]["S"]] = Item


class Run(unittest.TestCase):
    ENV = {"WORKERS": '["family-identity"]', "ZONES": json.dumps([ZONE]), "TUNNELS": "[]", "BUCKETS": "[]", "NAMESPACES": "[]",
           "EVERY_WRITE": "false", "RELEASE_TOKENS": json.dumps(TOKENS), "CF_ACCOUNT_ID": ACCOUNT, "CF_TOKEN_SECRET": "audit",
           "TELEGRAM_SECRET": "bot", "TOPIC_ARN": "topic", "STATE_TABLE": "told", "ADMIN_TOKEN_ID": "",
           "HOSTS": '["api.example.com"]', "APPS": '["app"]', "POLICIES": "[]", "GROUPS": "[]"}

    def setUp(self):
        self.table = Table()

    def run_it(self, *bodies, run="recent", env=None, mail_down=False, telegram_down=False, mail_sends=None, during_mail=None):
        opener, seen = pages(*bodies)
        telegram_opener, telegrams = pages(OSError("https://example.com/bot1:synthetic") if telegram_down else {})
        secrets, cloudwatch, sns = mock.Mock(), mock.Mock(), mock.Mock()
        values = {"audit": "synthetic\n", "bot": json.dumps({"bot_token": "1:synthetic", "chat_id": "2"})}
        secrets.get_secret_value.side_effect = lambda SecretId: {"SecretString": values[SecretId]}
        if mail_down:
            sns.publish.side_effect = OSError("down")
        if mail_sends is not None:
            sns.publish.side_effect = [None] * mail_sends + [OSError("down")] * 99
        if during_mail:
            sns.publish.side_effect = lambda **_: during_mail()
        now = datetime(2026, 1, 1, 12, 30, tzinfo=timezone.utc)
        with mock.patch.dict(os.environ, {**self.ENV, **(env or {})}), contextlib.redirect_stdout(io.StringIO()) as out:
            try:
                result = watch.watch(run, secrets, cloudwatch, self.table, sns, now=now, opener=opener, telegram_opener=telegram_opener)
            except Exception as e:  # noqa: BLE001
                result = e
        return mock.Mock(result=result, seen=seen, out=out.getvalue(), subjects=[c.kwargs["Subject"] for c in sns.publish.call_args_list],
                         metrics=[{m["MetricName"]: m["Value"] for m in c.kwargs["MetricData"]} for c in cloudwatch.put_metric_data.call_args_list],
                         mail=[c.kwargs["Message"] for c in sns.publish.call_args_list],
                         telegram=[json.loads(r.data)["text"] for r in telegrams])

    def test_every_page_is_counted_and_told_once_on_each_channel(self):
        first = self.run_it(page([entry(id="1")], "next"), page([entry(token=RELEASE, id="2"), entry("GET", id="3"), entry(id="4")]))
        self.assertEqual(first.result, {"entries": 4, "outside_release": 2})
        self.assertEqual(first.metrics, [{"Changes": 2, "Looked": 1}])
        self.assertIn("since=2026-01-01T11%3A30%3A00Z&before=2026-01-01T12%3A30%3A00Z", first.seen[0].full_url)
        self.assertIn("cursor=next", first.seen[1].full_url)
        self.assertEqual(first.mail, first.telegram)
        self.assertEqual(first.mail[0].count("- Worker family-identity: update, by a token, 2026-01-01 12:01 UTC"), 2)
        again = self.run_it(page([entry(id="1"), entry(id="4")]))
        self.assertEqual((again.mail, again.telegram, again.out), ([], [], ""))
        later = self.run_it(page([entry(id="1"), entry(id="5")]))
        self.assertIn("1 change(s)", later.mail[0])
        self.assertEqual(later.mail, later.telegram)

    def test_a_message_has_no_address_id_or_path(self):
        ran = self.run_it(page([entry(context="dash", id="9")]))
        self.assertIn("by a person", ran.mail[0])
        for secret in ("@", OTHER, ACCOUNT, "/", "workers/scripts"):
            self.assertNotIn(secret, ran.mail[0])
        self.assertIn(OTHER, ran.out)
        self.assertIn(": live log session create,", watch.line({**entry("POST", "workers/scripts/family-identity/tails"),
                                                              "action": {"type": "create"}}, "Worker family-identity"))
        refused = entry()
        refused["action"]["result"] = "failure"
        self.assertIn("not successful", watch.message([(refused, "Access")]))

    def test_one_channel_failing_leaves_the_other_and_is_tried_again(self):
        for down in ("mail", "telegram"):
            self.table = Table()
            ran = self.run_it(page([entry()]), **{f"{down}_down": True})
            self.assertIsInstance(ran.result, RuntimeError)
            self.assertNotIn("synthetic", str(ran.result) + ran.out)
            self.assertEqual(len(ran.telegram if down == "mail" else ran.mail), 1)
            self.assertEqual(ran.metrics, [{"Changes": 1, "Looked": 1}, {"NotSent": 1}])
            again = self.run_it(page([entry()]))
            self.assertEqual((len(again.mail), len(again.telegram)), (1, 0) if down == "mail" else (0, 1), down)

    def test_the_daily_run_reads_two_days_and_counts_only_what_is_new(self):
        self.run_it(page([entry(id="1")]))
        late = entry(id="late")
        late["action"]["time"] = "2025-12-31T01:00:00Z"
        daily = self.run_it(page([entry(id="1"), late]), run="daily")
        self.assertIn("since=2025-12-30T12%3A30%3A00Z", daily.seen[0].full_url)
        self.assertEqual(daily.metrics, [{"Changes": 1, "DailyLooked": 1}])
        self.assertIn("1 change(s)", daily.mail[0])

    def test_the_rest_of_the_zone_and_access_is_one_mail_a_day_with_nothing_left_out(self):
        other = [entry("PUT", "access/apps/x/policies/y", id=f"o{n}") for n in range(30)]
        other.append(entry("POST", uri=f"/zones/{ZONE}/dns_records", id="dns", resource={"request": {"name": "p.example.com"}}))
        recent = self.run_it(page(other))
        self.assertEqual((recent.mail, recent.telegram, recent.metrics), ([], [], [{"Changes": 0, "Looked": 1}]))
        daily = self.run_it(page(other), run="daily")
        self.assertEqual((len(daily.mail), daily.telegram, daily.metrics), (1, [], [{"Changes": 0, "DailyLooked": 1}]))
        self.assertIn("31 other change(s)", daily.mail[0])
        self.assertIn("- 30 x Access: policy update, by a token", daily.mail[0])
        self.assertIn("- 1 x a zone: DNS, routes, rules, certificates, scripts, mail or settings: DNS record update, by a token", daily.mail[0])
        self.assertEqual(self.run_it(page(other), run="daily").mail, [])

    def test_a_burst_goes_out_whole_in_several_messages(self):
        burst = [entry(id=f"b{n}") for n in range(45)]
        ran = self.run_it(page(burst))
        for sent in (ran.mail, ran.telegram):
            self.assertEqual([m.count("\n- ") for m in sent], [20, 20, 5])
            self.assertTrue(all(len(m) <= 4096 for m in sent))
        longest = {**entry("POST", uri=f"/zones/{ZONE}/settings/x"), "action": {"type": "delete", "result": "no",
                   "time": "2026-01-01T12:00:00Z"}, "actor": {}}
        self.assertLessEqual(len(watch.message([(longest, watch.ZONE)] * watch.LINES)), 4096)
        self.assertEqual(self.run_it(page(burst)).mail, [])

    def test_what_no_message_carried_is_not_marked_and_goes_next_run(self):
        burst = [entry(id=f"b{n}") for n in range(45)]
        ran = self.run_it(page(burst), mail_sends=1)
        self.assertIsInstance(ran.result, RuntimeError)
        told = [key for key, item in self.table.items.items() if key.startswith("mail#") and "held" not in item]
        self.assertEqual(sorted(told), sorted(f"mail#b{n}" for n in range(20)))
        again = self.run_it(page(burst))
        self.assertEqual([m.count("\n- ") for m in again.mail], [20, 5])
        self.assertEqual(again.telegram, [])

    def test_nothing_is_marked_told_while_its_message_is_on_its_way(self):
        # A run that dies here must leave the entry to another.
        seen = []
        self.run_it(page([entry()]), during_mail=lambda: seen.append(dict(self.table.items["mail#1"])))
        self.assertIn("held", seen[0])
        self.assertNotIn("held", self.table.items["mail#1"])

    def test_two_runs_side_by_side_send_an_entry_once(self):
        # An hour old to the second: in the 5-minute run's window and in the daily one's.
        edge = entry(id="edge")
        edge["action"]["time"] = "2026-01-01T11:30:00Z"
        other = []
        first = self.run_it(page([edge]), during_mail=lambda: other.append(self.run_it(page([edge]), run="daily")))
        self.assertEqual(len(other), 1)
        self.assertEqual(len(first.mail) + len(other[0].mail), 1)
        self.assertEqual(len(first.telegram) + len(other[0].telegram), 1)

    def test_an_entry_at_the_hours_edge_that_only_the_daily_run_sees_is_told(self):
        for age in ("12:29:00", "11:31:00", "11:30:00", "11:29:00"):
            late = entry(id=age)
            late["action"]["time"] = f"2026-01-01T{age}Z"
            ran = self.run_it(page([late]), run="daily")
            self.assertEqual((len(ran.mail), len(ran.telegram)), (1, 1), age)

    def test_a_run_that_died_holding_an_entry_leaves_it_to_a_later_one(self):
        def at(seconds):
            return watch.Told(self.table, "told", datetime.fromtimestamp(1000 + seconds, timezone.utc))
        self.assertTrue(at(0).take("mail", entry()))
        self.assertFalse(at(300).take("mail", entry()))
        self.assertEqual(len(at(300).new("mail", [(entry(), "x")])), 1)
        self.assertTrue(at(watch.HELD_SECONDS + 1).take("mail", entry()))
        at(0).add("mail", [(entry(), "x")])
        self.assertFalse(at(10 ** 6).take("mail", entry()))
        self.assertGreater(watch.HELD_SECONDS, int(re.search(r"timeout\s+= (\d+)", TF)[1]))
        self.assertLessEqual(watch.HELD_SECONDS, 600, "a later run of the same hour has to get it")

    def test_a_quiet_window_is_a_zero_that_was_looked_at(self):
        ran = self.run_it(page([]))
        self.assertEqual((ran.metrics, ran.mail), ([{"Changes": 0, "Looked": 1}], []))

    def test_a_run_that_could_not_look_raises_and_puts_nothing(self):
        for bodies in ((OSError("down"),), ({"success": False, "errors": [], "result": []},), ({"success": True},), ([],),
                       (page([entry()], "next"), OSError("down")), (page([], "again"),)):
            ran = self.run_it(*bodies)
            self.assertIsInstance(ran.result, Exception, bodies)
            self.assertEqual((ran.metrics, ran.mail), ([], []), bodies)
        self.assertEqual(len(ran.seen), watch.RUNS["recent"]["pages"])
        ran = self.run_it(page([]), env={"WORKERS": "[]"})
        self.assertIsInstance(ran.result, ValueError)
        self.assertEqual(ran.metrics, [])
        ran = self.run_it(OSError("down"), run="daily")
        self.assertEqual(ran.metrics, [])


def variable(name):
    return re.search(rf'^variable "{name}" \{{\n(.*?)^\}}', TF, re.M | re.S)[1]


def resource(kind, name):
    return re.search(rf'^resource "{kind}" "{name}" \{{\n(.*?)^\}}', TF, re.M | re.S)[1]


class Terraform(unittest.TestCase):
    def test_on_by_default_and_when_off_nothing_exists(self):
        self.assertRegex(variable("family_prod_change_watch_enabled"), r"default\s+= true")
        self.assertIn("family_prod_change_watch         = var.family_prod_change_watch_enabled ? 1 : 0", TF)
        self.assertRegex(TF, r"(?s)family_prod_change_watch_runs = var\.family_prod_change_watch_enabled \? \{.*?\n  \} : \{\}\n")
        blocks = re.findall(r'^(resource|data|module|output|import|ephemeral|provider|check) "(\w+)".*?\{\n(.*?)^\}', TF, re.M | re.S)
        self.assertEqual(len(blocks), 19)
        gates = (r"count\s+= local\.family_prod_change_watch",
                 r"for_each\s+= local\.family_prod_change_watch_runs",
                 r"for_each\s+= aws_cloudwatch_event_rule\.family_prod_change_watch")
        for kind, name, body in blocks:
            self.assertIn(kind, ("resource", "data"))
            self.assertTrue(any(re.search(rf"(?m)^  {g}$", body) for g in gates), (kind, name))
        self.assertIn("var.family_prod_change_watch_enabled ? [aws_sns_topic.cost_alerts.arn] : []", TF)
        # The one existing resource that changes gains nothing while it is off: the splat is then empty.
        self.assertIn("[aws_iam_role.alert_telegram.arn], aws_iam_role.family_prod_change_watch[*].arn)",
                      (ROOT / "alert-telegram.tf").read_text())

    def test_the_defaults_and_the_route(self):
        self.assertRegex(variable("family_prod_change_watch_workers"), r'default\s+= \["family-identity"\]')
        for name, default in (("release_tokens", r"\{\}"), ("account_id", "null"), ("zone_ids", "null"), ("hostnames", "null"),
                              ("every_write", "false"), ("bucket_names", r"\[\]"), ("durable_object_namespace_ids", r"\[\]"),
                              ("access_app_ids", r"\[\]"), ("access_policy_ids", r"\[\]"), ("access_group_ids", r"\[\]"),
                              ("admin_token_id", "null")):
            self.assertRegex(variable(f"family_prod_change_watch_{name}"), rf"default\s+= {default}\n")
        hosts = re.search(r"(?s)family_prod_change_watch_hosts = var\.family_prod_change_watch_hostnames != null \?.*?: \[\n(.*?)\n  \]\n", TF)[1]
        self.assertEqual([h.strip().rstrip(",") for h in hosts.splitlines()],
                         ["local.family_production_api_host", "local.family_production_sync_host",
                          "local.family_email_sender.domain", '"family-identity.dolphin-labs.dev"', '"family.dolphin-labs.dev"'])
        for host in ("family-identity.dolphin-labs.dev", "family.dolphin-labs.dev"):
            for name in (host, host.split(".")[0], "x." + host):
                self.assertTrue(watch.touches(name, host), (name, host))
            for name in ("family-identity-stage.dolphin-labs.dev", "family-stage", "other.dolphin-labs.dev"):
                self.assertFalse(watch.touches(name, host), (name, host))
        self.assertIn("endpoint  = local.browser_manager_owner", TF)
        self.assertIn("permission_groups = [{ id = local.account_settings_read }]", TF)
        self.assertNotIn("aws.family", TF)
        for run, rate in (("recent", "5 minutes"), ("daily", "1 day")):
            self.assertRegex(TF, rf'{run}\s+= \{{ name = "[a-z-]+", rate = "rate\({rate}\)"')

    def test_the_four_alarms(self):
        self.assertEqual(TF.count('resource "aws_cloudwatch_metric_alarm"'), 4)
        changed = resource("aws_cloudwatch_metric_alarm", "family_prod_cloudflare_changed")
        self.assertRegex(changed, r'metric_name\s+= "Changes"')
        self.assertRegex(changed, r"threshold\s+= 1\n")
        self.assertRegex(changed, r"alarm_actions\s+= aws_sns_topic\.family_prod_change_watch\[\*\]\.arn\n")
        self.assertNotIn("ok_actions", changed)
        blind = resource("aws_cloudwatch_metric_alarm", "family_prod_cloudflare_watch_blind")
        self.assertRegex(blind, r'metric_name\s+= "Looked"')
        self.assertRegex(blind, r'treat_missing_data\s+= "breaching"')
        self.assertNotIn("Errors", blind)
        errors = resource("aws_cloudwatch_metric_alarm", "family_prod_cloudflare_watch_errors")
        self.assertIn('"FILL(notsent, 0) + FILL(daily, 0)"', errors)
        self.assertIn('family_prod_change_watch["daily"].function_name', errors)
        daily = resource("aws_cloudwatch_metric_alarm", "family_prod_cloudflare_watch_daily")
        self.assertRegex(daily, r'metric_name\s+= "DailyLooked"')
        self.assertRegex(daily, r'treat_missing_data\s+= "breaching"')
        self.assertRegex(daily, r"period\s+= 3600\n\s+evaluation_periods\s+= 25\n\s+datapoints_to_alarm = 25\n")
        for alarm in (blind, errors, daily):
            self.assertRegex(alarm, r"alarm_actions\s+= local\.family_prod_change_watch_notify")

    def test_secret_policy_precedes_token_value_and_lambda(self):
        pol = resource("aws_secretsmanager_secret_policy", "family_prod_change_watch")
        self.assertIn("block_public_policy = true", pol)
        self.assertIn("secretsmanager:BatchGetSecretValue", pol)
        ver = resource("aws_secretsmanager_secret_version", "family_prod_change_watch")
        self.assertIn("depends_on = [aws_secretsmanager_secret_policy.family_prod_change_watch]", ver)
        fn = resource("aws_lambda_function", "family_prod_change_watch")
        for dep in ("aws_secretsmanager_secret_policy.family_prod_change_watch",
                    "aws_secretsmanager_secret_version.family_prod_change_watch",
                    "aws_secretsmanager_secret_policy.alert_telegram"):
            self.assertIn(dep, fn)

    def test_nothing_else_is_given_a_part_in_it(self):
        for path in [*ROOT.glob("*.tf"), *ROOT.glob("modules/**/*.tf")]:
            if path.name not in ("family-prod-change-watch.tf", "alert-telegram.tf"):
                self.assertNotRegex(path.read_text(), r"family.prod.change.watch|ProdChangeWatch", str(path))


if __name__ == "__main__":
    unittest.main(buffer=True)
