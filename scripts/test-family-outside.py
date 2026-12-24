#!/usr/bin/env python3
"""scripts/family-outside.py against a real TLS server on this machine, and what family-outside.tf promises of it."""

import contextlib
import http.server
import importlib.util
import io
import json
import os
import pathlib
import re
import socket
import ssl
import subprocess
import tempfile
import sys
import threading
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("family_outside", ROOT / "scripts/family-outside.py")
outside = importlib.util.module_from_spec(spec)
spec.loader.exec_module(outside)
TF = (ROOT / "family-outside.tf").read_text()

API = {"site": "staging", "service": "api", "host": "family.example.com", "path": "/healthz", "status": 200,
       "says": {"family": "on"}}
SYNC = {**API, "service": "sync", "path": "/sync/v1/connect", "status": 404,
        "says": {"error": "Not Found", "statusCode": 404}}


class Answers(http.server.BaseHTTPRequestHandler):
    given = {}

    sent = {}

    def do_GET(self):
        Answers.sent = dict(self.headers)
        status, body = self.given[self.path]
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Dual(http.server.ThreadingHTTPServer):
    address_family = socket.AF_INET6

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


class FamilyOutside(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.dir.cleanup)
        cls.cert, key = f"{cls.dir.name}/cert.pem", f"{cls.dir.name}/key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-keyout", key,
                        "-out", cls.cert, "-subj", "/CN=family.example.com",
                        "-addext", "subjectAltName=DNS:family.example.com"], check=True, capture_output=True)
        cls.server = Dual(("::", 0), Answers)
        served = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        served.load_cert_chain(cls.cert, key)
        cls.server.socket = served.wrap_socket(cls.server.socket, server_side=True)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.server.shutdown)

    def setUp(self):
        Answers.given = {"/healthz": (200, b'{"ok":true,"family":"on"}'),
                         "/sync/v1/connect": (404, b'{"error":"Not Found","statusCode":404}')}

    def run_it(self, network="IPv4", targets=(API, SYNC), address=None, port=None, trusted=True):
        """The metric lines of one run, with the host's address made up."""
        address = address or {"IPv4": "127.0.0.1", "IPv6": "::1"}[network]
        asked = []

        def look_up(host, _port, kind, _type):
            asked.append((host, _port, kind))
            place = (address, port or self.port) + ((0, 0) if kind == socket.AF_INET6 else ())
            return [(kind, socket.SOCK_STREAM, 0, "", place)]

        context = ssl.create_default_context(cafile=self.cert if trusted else None)
        out = io.StringIO()
        with mock.patch.dict(os.environ, NETWORK=network, TARGETS=json.dumps(targets)), \
                mock.patch.object(outside.socket, "getaddrinfo", look_up), \
                mock.patch.object(outside.ssl, "create_default_context", lambda: context), \
                contextlib.redirect_stdout(out):
            outside.handler({})
        kind = {"IPv4": socket.AF_INET, "IPv6": socket.AF_INET6}[network]
        self.assertEqual(asked, [("family.example.com", 443, kind)] * len(targets))
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def answered(self, **how):
        return [line["Answered"] for line in self.run_it(**how)]

    def test_both_answer_over_each_network(self):
        for network in ("IPv4", "IPv6"):
            lines = self.run_it(network)
            self.assertEqual([(l["Site"], l["Service"], l["Network"], l["Answered"]) for l in lines],
                             [("staging", "api", network, 1), ("staging", "sync", network, 1)])
            self.assertNotIn("Wrong", lines[0])

    def test_the_metric_is_the_one_the_alarms_watch(self):
        told = self.run_it()[0]["_aws"]["CloudWatchMetrics"][0]
        self.assertIn(f'namespace           = "{told["Namespace"]}"', TF)
        self.assertIn(f'metric_name         = "{told["Metrics"][0]["Name"]}"', TF)
        dimensions = re.search(r"dimensions = \{(.*?)\}", TF, re.S).group(1)
        self.assertEqual(re.findall(r"^\s*(\w+)\s*=", dimensions, re.M), told["Dimensions"][0])

    def test_one_that_is_away_does_not_hide_the_other(self):
        Answers.given["/sync/v1/connect"] = (502, b"<html>bad gateway</html>")
        self.assertEqual(self.answered(), [1, 0])
        Answers.given["/healthz"] = (200, b'{"ok":true,"family":"off"}')
        self.assertEqual(self.answered(), [0, 0])

    def test_the_tunnels_own_404_is_not_the_sync_service(self):
        Answers.given["/sync/v1/connect"] = (404, b"")
        self.assertEqual(self.answered(), [1, 0])

    def rules_said(self, state, api=True):
        body = {"ok": True, "family": "on", **({} if state is None else {"databaseRules": state})}
        Answers.given["/healthz"] = (200, json.dumps(body).encode()) if api else (502, b"")
        line, other = self.run_it(targets=({**API, "rules": True}, SYNC))
        self.assertEqual(line["Answered"], int(api))  # the rules never count as an outage
        for of in (line, other):  # what a line declares as a metric is what it carries
            declared = [m["Name"] for told in of["_aws"]["CloudWatchMetrics"][1:] for m in told["Metrics"]]
            self.assertEqual(sorted(declared), sorted(k for k in of if k.startswith(("Rules", "Sweep", "Slot", "Visitor", "Certificate"))))
        self.assertEqual([k for k in other if k.startswith("Rules")], [])
        return {k: v for k, v in line.items() if k.startswith("Rules")}

    def test_what_the_api_says_of_its_databases_rules(self):
        self.assertEqual(self.rules_said("ok"), {"RulesUnclear": 0, "RulesDiffer": 0})
        self.assertEqual(self.rules_said("differs"), {"RulesUnclear": 0, "RulesDiffer": 1})
        for unclear in (None, "unknown", "off", "a word nobody has heard of", ["ok"], 1):  # None: it doesn't say
            self.assertEqual(self.rules_said(unclear), {"RulesUnclear": 1}, unclear)  # and no all-clear

    def test_an_api_that_is_away_says_nothing_of_the_rules(self):
        self.assertEqual(self.rules_said("differs", api=False), {})

    def test_the_rules_have_two_alarms_of_their_own(self):
        Answers.given["/healthz"] = (200, b'{"family":"on","databaseRules":"ok"}')
        told = self.run_it(targets=({**API, "rules": True},))[0]["_aws"]["CloudWatchMetrics"][1]
        told = {**told, "Metrics": [m for m in told["Metrics"] if m["Name"].startswith("Rules")]}
        alarm = re.search(r'resource "aws_cloudwatch_metric_alarm" "family_outside_rules" \{.*?\n\}', TF, re.S).group(0)
        kinds = re.search(r"family_outside_rules_alarms = \{\n(.*?)\n  \}", TF, re.S).group(1)
        self.assertEqual(dict(re.findall(r'metric = "(\w+)", minutes = (\d+)', kinds)), {"RulesDiffer": "1", "RulesUnclear": "5"})
        self.assertEqual({m["Name"] for m in told["Metrics"]}, {"RulesDiffer", "RulesUnclear"})
        self.assertEqual(told["Dimensions"], [["Site"]])
        self.assertRegex(alarm, r"dimensions\s+= \{ Site = local\.family_outside_site \}")
        self.assertIn(f'"{told["Namespace"]}"', alarm)
        self.assertRegex(alarm, r'statistic\s+= "Maximum"')
        self.assertRegex(alarm, r'comparison_operator = "GreaterThanOrEqualToThreshold"\n\s+threshold\s+= 1\n')
        self.assertRegex(alarm, r'treat_missing_data\s+= "ignore"')
        for which in ("alarm_actions", "ok_actions"):
            self.assertRegex(alarm, which + r"\s+= \[aws_sns_topic\.cost_alerts\.arn\]")
        self.assertRegex(TF, r'api = \{[^\n]*rules = true \}')

    def sweep_said(self, state):
        body = {"family": "on", **({} if state is None else {"sweep": state})}
        Answers.given["/healthz"] = (200, json.dumps(body).encode())
        line = self.run_it(targets=({**API, "rules": True},))[0]
        self.assertEqual(line["Answered"], 1)  # a late sweep is not an outage
        return line.get("SweepLate")

    def test_what_the_api_says_of_its_sweep(self):
        self.assertEqual(self.sweep_said("ok"), 0)
        self.assertIsNone(self.sweep_said("starting"))
        for bad in ("late", None, "a word nobody has heard of"):
            self.assertEqual(self.sweep_said(bad), 1, bad)

    def test_a_replication_slot_nobody_reads(self):
        for word, unread in (("ok", 0), ("unused", 1), ("unknown", 1), (None, None)):
            body = {"family": "on", **({} if word is None else {"replicationSlots": word})}
            Answers.given["/healthz"] = (200, json.dumps(body).encode())
            self.assertEqual(self.run_it(targets=({**API, "rules": True},))[0].get("SlotUnread"), unread, word)
        tf = re.search(r'resource "aws_cloudwatch_metric_alarm" "family_outside_slot" \{.*?\n\}', TF, re.S).group(0)
        self.assertIn('metric_name         = "SlotUnread"', tf)

    def test_the_word_on_visitor_addresses(self):
        for word, bad in (("on", 0), ("off", 0), ("checking", 1), ("misconfigured", 1), ("refused", 1), ("new word", 1), (None, None)):
            body = {"family": "on", **({} if word is None else {"visitorAddress": word})}
            Answers.given["/healthz"] = (200, json.dumps(body).encode())
            self.assertEqual(self.run_it(targets=({**API, "rules": True},))[0].get("VisitorAddressBad"), bad, word)
        tf = re.search(r'resource "aws_cloudwatch_metric_alarm" "family_outside_visitor" \{.*?\n\}', TF, re.S).group(0)
        self.assertIn('metric_name         = "VisitorAddressBad"', tf)
        for setting in (r"evaluation_periods\s+= 10", r'statistic\s+= "Maximum"', r"threshold\s+= 1",
                        r'comparison_operator\s+= "GreaterThanOrEqualToThreshold"', r'treat_missing_data\s+= "ignore"',
                        r"alarm_actions\s+= \[aws_sns_topic\.cost_alerts\.arn\]", r"ok_actions\s+= \[aws_sns_topic\.cost_alerts\.arn\]",
                        r"dimensions\s+= \{ Site = local\.family_outside_site \}"):
            self.assertRegex(tf, setting + r"(\n| +#)")

    def test_the_certificates_days_are_counted_even_when_the_answer_is_wrong(self):
        self.assertEqual([l["CertificateDays"] for l in self.run_it()], [1, 1])  # made for 2 days, a moment ago
        Answers.given["/healthz"] = (502, b"")
        self.assertEqual(self.run_it()[0]["CertificateDays"], 1)
        self.assertNotIn("CertificateDays", self.run_it(trusted=False)[0])

    def test_the_sweep_and_the_certificate_alarms_watch_what_is_published(self):
        published = {m["Name"] for told in self.sweep_line()["_aws"]["CloudWatchMetrics"][1:] for m in told["Metrics"]}
        for name, metric in (("sweep", "SweepLate"), ("certificate", "CertificateDays")):
            alarm = re.search(r'resource "aws_cloudwatch_metric_alarm" "family_outside_' + name + r'" \{.*?\n\}', TF, re.S).group(0)
            self.assertIn(f'metric_name         = "{metric}"', alarm)
            self.assertIn(metric, published)
            self.assertRegex(alarm, r'treat_missing_data\s+= "ignore"')
            for which in ("alarm_actions", "ok_actions"):
                self.assertRegex(alarm, which + r"\s+= \[aws_sns_topic\.cost_alerts\.arn\]")
            self.assertRegex(alarm, r"dimensions\s+= \{ Site = local\.family_outside_site \}")
            self.assertRegex(alarm, r"evaluation_periods\s+= 5\n")
            wanted = {"sweep": ("Maximum", "GreaterThanOrEqualToThreshold", "1"),
                      "certificate": ("Minimum", "LessThanThreshold", r"tonumber\(each\.key\)")}[name]
            for setting, value in zip(("statistic", "comparison_operator", "threshold"), wanted):
                self.assertRegex(alarm, setting + r'\s+= "?' + value + r'"?\n')
        self.assertIn('for_each            = toset(["14", "7"])', TF)

    def sweep_line(self):
        Answers.given["/healthz"] = (200, b'{"family":"on","databaseRules":"ok","sweep":"ok"}')
        return self.run_it(targets=({**API, "rules": True},))[0]

    def identity(self, status=200, expected=False, live=False, off_is_wrong=False, **words):
        said = {"directory": "ok", "wrapping": "ok", "locks": "ok", "finding": "off", "index": "off", "dates": "ok", **words}
        Answers.given["/health"] = (status, json.dumps(said).encode())
        target = {**API, "site": "identity-staging", "service": "identity", "path": "/health", "says": {}, "promises": True, "closing": expected,
                  "waits_live": live, "off_is_wrong": off_is_wrong, "access": "/example/access"}
        with mock.patch.dict(outside._headers, {"/example/access": (outside.time.monotonic(), {"CF-Access-Client-Secret": "example-secret"})}):
            return self.run_it(targets=(target,))[0]

    def test_a_case_that_waits_for_a_person(self):
        waits = lambda **how: self.identity(**how).get("EndingWaits")
        for word, value in (("off", 0), ("ok", 0), ("long", 1), ("stopped", 2), ("a word nobody knows", 2), (None, 2), (["ok"], 2)):
            for live in (False, True):
                self.assertEqual(waits(live=live, endingWaits=word), value, word)
        self.assertIsNone(waits())  # from before the word
        self.assertEqual(waits(live=True), 2)  # it has to say it, and doesn't
        self.assertEqual(waits(live=True, off_is_wrong=True, endingWaits="off"), 2)
        self.assertEqual(waits(off_is_wrong=True, endingWaits="ok"), 0)
        for job, value in (("off", 0), ("ok", 0), ("waiting", 0), ("overdue", 0), ("late", 2), ("failed", 2), ("a word nobody knows", 2)):
            self.assertEqual(waits(endingWaits="ok", ending=job), value, job)
        self.assertNotIn("EndingWaits", self.identity(503, endingWaits="ok"))  # no answer is no all-clear

    def test_the_token_comes_from_the_store_and_is_read_again(self):
        asked = []

        class Store:
            def get_parameter(self, Name, WithDecryption):
                asked.append((Name, WithDecryption))
                return {"Parameter": {"Value": json.dumps({"CF-Access-Client-Id": f"id-{len(asked)}"})}}

        settings = {}
        boto3 = types.SimpleNamespace(client=lambda name, config: settings.update(name=name, **config) or Store())
        botocore = types.SimpleNamespace(Config=lambda **how: how)
        with mock.patch.dict(sys.modules, {"boto3": boto3, "botocore": types.ModuleType("botocore"), "botocore.config": botocore}), mock.patch.dict(outside._headers, clear=True), \
                mock.patch.object(outside.time, "monotonic", side_effect=[1000, 1500, 1601, 1601]):
            self.assertEqual([outside.access("/x")["CF-Access-Client-Id"] for _ in range(3)], ["id-1", "id-1", "id-2"])
        self.assertEqual(asked, [("/x", True)] * 2)
        self.assertTrue(settings["use_dualstack_endpoint"])  # one of the two functions has IPv6 alone

    def test_a_held_token_outlives_a_failed_read_and_a_refused_one_does_not_stay(self):
        class Away:
            def client(self, *_, **__):
                raise RuntimeError("away")
        with mock.patch.dict(sys.modules, {"boto3": Away(), "botocore": types.ModuleType("botocore"), "botocore.config": types.SimpleNamespace(Config=lambda **how: how)}):
            with mock.patch.dict(outside._headers, {"/x": (outside.time.monotonic() - 700, {"a": "held"})}):
                self.assertEqual(outside.access("/x"), {"a": "held"})
            with self.assertRaises(RuntimeError):
                outside.access("/never-read")
        for status, stays in ((200, True), (503, True), (302, False), (401, False), (403, False)):
            Answers.given["/health"] = (status, b"{}")
            with mock.patch.dict(outside._headers, {"/x": (outside.time.monotonic(), {"a": "b"})}):
                self.run_it(targets=({**API, "path": "/health", "says": {}, "promises": True, "access": "/x"},))
                self.assertEqual("/x" in outside._headers, stays, status)

    def test_a_token_that_cannot_be_read_counts_as_no_answer(self):
        with mock.patch.object(outside, "access", side_effect=RuntimeError("example-secret")):
            with contextlib.redirect_stdout(io.StringIO()) as out, mock.patch.dict(os.environ, NETWORK="IPv4", TARGETS=json.dumps([{**API, "access": "/x"}])):
                outside.handler({})
        line = json.loads(out.getvalue())
        self.assertEqual((line["Answered"], line["Wrong"]), (0, "RuntimeError"))

    def test_the_identity_service(self):
        well = self.identity()
        self.assertEqual((well["Answered"], well["Unwell"]), (1, 0))
        self.assertNotIn("Because", well)
        self.assertEqual(Answers.sent["CF-Access-Client-Secret"], "example-secret")
        unwell = self.identity(503, locks="failed")
        self.assertNotIn("=off", unwell["Wrong"])
        self.assertEqual(unwell["CertificateDays"], 1)
        self.assertEqual(unwell["Answered"], 0)
        self.assertIn("locks=failed", unwell["Wrong"])
        self.assertNotIn("Unwell", unwell)

    def test_three_rare_faults_share_a_number_and_the_log_says_which(self):
        for words, state, because in (({"index": "late"}, 1, "index=late"), ({"index": "failed"}, 1, "index=failed"), ({"dates": "waiting"}, 1, "dates=waiting"), ({"dates": "failed"}, 1, "dates=failed"),
                                      ({"householdClosing": "late"}, 2, "householdClosing=late"), ({"householdClosing": "failed"}, 2, "householdClosing=failed"),
                                      ({"householdClosing": "a word nobody knows"}, 2, "householdClosing=a word nobody knows"),
                                      ({"index": "late", "householdClosing": "late"}, 2, "index=late, householdClosing=late")):
            line = self.identity(**words)
            self.assertEqual((line["Answered"], line["Unwell"], line["Because"]), (1, state, because))
        for words in ({"householdClosing": "ok"}, {"householdClosing": "off"}, {}):
            self.assertEqual(self.identity(**words)["Unwell"], 0, words)
            self.assertEqual(self.identity(expected=True, **words)["Unwell"], 0 if words.get("householdClosing") == "ok" else 2, words)

    def test_the_alarms_on_what_the_directory_says(self):
        tf = (ROOT / "family-outside-identity.tf").read_text()
        self.assertEqual(re.findall(r'^    ([\w-]+)\s+= \{ metric = "(\w+)", minutes = (\d+), from = (\d)', tf, re.M), [
            ("unwell", "Unwell", "3", "1"), ("household-open", "Unwell", "3", "2"), ("case-waits", "EndingWaits", "2", "1"), ("job-stopped", "EndingWaits", "2", "2")])
        alarm = re.search(r'resource "aws_cloudwatch_metric_alarm" "family_outside_identity_words" \{.*?\n\}', tf, re.S).group(0)
        for setting in (r"metric_name\s+= each\.value\.metric", r"evaluation_periods\s+= each\.value\.minutes", r"period\s+= 60", r"threshold\s+= each\.value\.from", r'statistic\s+= "Maximum"',
                        r'comparison_operator\s+= "GreaterThanOrEqualToThreshold"', r'treat_missing_data\s+= "ignore"', r"ok_actions\s+= \[aws_sns_topic\.cost_alerts\.arn\]",
                        r"alarm_actions\s+= \[aws_sns_topic\.cost_alerts\.arn\]"):
            self.assertRegex(alarm, setting)

    def test_the_token_is_never_logged(self):
        for line in (self.identity(), self.identity(503), self.identity(302)):
            self.assertNotIn("example-secret", json.dumps(line))
        with mock.patch.object(outside.http.client.HTTPConnection, "request",
                               side_effect=ValueError("Invalid header value b'example-secret'")):
            self.assertNotIn("example-secret", json.dumps(self.identity()))

    def test_the_identity_alarms_watch_what_is_published(self):
        tf = (ROOT / "family-outside-identity.tf").read_text()
        metrics = {m["Name"] for told in self.identity(householdClosing="ok", endingWaits="ok")["_aws"]["CloudWatchMetrics"] for m in told["Metrics"]}
        self.assertEqual(metrics, set(re.findall(r'metric(?:_name)?\s+= "(\w+)"', tf)))
        self.assertNotIn("family_outside_asks_here", SECOND)  # the token stays in the first region

    def test_nobody_listens(self):
        with socket.socket() as taken:  # bound and not listening: refused
            taken.bind(("127.0.0.1", 0))
            lines = self.run_it(port=taken.getsockname()[1])
        self.assertEqual([l["Answered"] for l in lines], [0, 0])
        self.assertIn("ConnectionRefusedError", lines[0]["Wrong"])

    def test_no_address_of_that_kind(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ, NETWORK="IPv6", TARGETS=json.dumps([API])), \
                mock.patch.object(outside.socket, "getaddrinfo", side_effect=socket.gaierror("no AAAA")), \
                contextlib.redirect_stdout(out):
            outside.handler({})
        self.assertEqual(json.loads(out.getvalue())["Answered"], 0)

    def test_ipv4_written_as_ipv6_is_not_ipv6(self):
        lines = self.run_it("IPv6", address="::ffff:127.0.0.1")
        self.assertEqual([l["Answered"] for l in lines], [0, 0])
        self.assertIn("IPv4 written as IPv6", lines[0]["Wrong"])

    def test_a_certificate_nobody_trusts(self):
        self.assertEqual(self.answered(trusted=False), [0, 0])

    def test_the_ipv6_function_has_no_way_out_over_ipv4(self):
        self.assertNotRegex(re.sub(r"#.*", "", TF), r"0\.0\.0\.0/0|aws_internet_gateway|nat_gateway")

    def test_it_lives_in_the_primary_vpc_behind_its_own_routes(self):
        code = re.sub(r"#.*", "", TF)
        self.assertNotIn('resource "aws_vpc"', code)  # one of its own needs a flow log and an emptied default group
        self.assertIn("route_table_id = aws_route_table.family_outside.id", code)
        self.assertNotIn("peering", code)
        for setting in ("assign_ipv6_address_on_creation", "map_public_ip_on_launch"):  # Security Hub EC2.15
            self.assertRegex(code, setting + r"\s+= false")

    def test_silence_is_a_failure_and_only_the_one_alarm_sends(self):
        single = re.search(r'resource "aws_cloudwatch_metric_alarm" "family_outside" \{.*?\n\}', TF, re.S).group(0)
        whole = re.search(r'resource "aws_cloudwatch_composite_alarm" "family_outside" \{.*?\n\}', TF, re.S).group(0)
        self.assertIn('treat_missing_data  = "breaching"', single)
        self.assertNotIn("_actions", single)
        for which in ("alarm_actions", "ok_actions"):
            self.assertRegex(whole, which + r"\s+= \[aws_sns_topic\.cost_alerts\.arn\]")


SECOND = (ROOT / "family-outside-second.tf").read_text()


class TheSecondWatcher(unittest.TestCase):
    """family-outside-second.tf: the same checks from a region that is not Family's, with the way to the owner there."""

    def blocks(self, kind):
        return re.findall(r'^resource "' + kind + r'" "\w+" \{.*?^\}', SECOND, re.S | re.M)

    def test_everything_it_makes_is_in_the_second_region(self):
        made = re.findall(r'^resource "(\w+)" "(\w+)" \{(.*?)^\}', SECOND, re.S | re.M)
        self.assertGreater(len(made), 15)
        for kind, name, body in made:
            if not kind.startswith("aws_iam_"):
                self.assertIn("provider", body, f"{kind}.{name}")
                self.assertIn("aws.outside_second", body, f"{kind}.{name}")
        self.assertIn('source = "./modules/family-alerts"\n  providers = {\n    aws = aws.outside_second\n  }', SECOND)

    def test_it_reads_and_tells_nothing_in_familys_region(self):
        # (The variable's own rule names Family's regions, to refuse them.)
        code = re.sub(r'(?ms)#[^\n]*$|^variable "family_outside_second_region" \{.*?^\}', "", SECOND)
        for named in ("cost_alerts", "us-west-1", "aws.family_prod", "aws_sns_topic."):
            self.assertNotIn(named, code)

    def test_it_cannot_be_put_in_familys_region_or_its_backup_region(self):
        self.assertIn('!contains(["us-west-1", "us-west-2"]', SECOND)

    def test_a_watcher_that_stops_counts_as_family_not_answering(self):
        (alarm,) = self.blocks("aws_cloudwatch_metric_alarm")
        self.assertRegex(alarm, r'treat_missing_data\s+= "breaching"')
        (over,) = self.blocks("aws_cloudwatch_composite_alarm")
        for which in ("alarm_actions", "ok_actions"):
            self.assertRegex(over, which + r"\s+= \[module\.family_outside_alerts\[0\]\.ingress_topic_arn\]")

    def test_it_asks_what_the_first_asks(self):
        for text in (TF, SECOND):
            self.assertIn("local.family_outside_asks", text)

    def test_its_telegram_secret_is_its_own_with_one_reader_and_no_value_here(self):
        policy = self.blocks("aws_secretsmanager_secret_policy")[0]
        self.assertEqual(re.findall(r"role/([\w-]+)", policy), ["family-alerts-telegram"])
        self.assertRegex(policy, r'Resource\s+= "\*"')
        self.assertNotIn("aws_secretsmanager_secret_version", SECOND)
        self.assertNotIn("replica", SECOND)

    def test_its_network_is_logged_and_it_alarms_on_no_rules_it_does_not_publish(self):
        self.assertIn("vpc-flow", self.blocks("aws_flow_log")[0])
        self.assertIn("rules = false", SECOND)


if __name__ == "__main__":
    unittest.main(buffer=True)
