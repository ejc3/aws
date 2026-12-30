#!/usr/bin/env python3
"""Tests for dolphin-speed-analytics.tf and scripts/dolphin-speed-analytics.py (offline)."""
from datetime import datetime, timezone
import importlib.util
import io
import json
from pathlib import Path
import unittest
from unittest import mock
import urllib.error

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "dolphin-speed-analytics.tf").read_text()
OBSERVABILITY_TF = (ROOT / "cloudflare-observability.tf").read_text()
PY_SRC = (ROOT / "scripts/dolphin-speed-analytics.py").read_text()

spec = importlib.util.spec_from_file_location("dolphin_speed_analytics", ROOT / "scripts/dolphin-speed-analytics.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

NOW = datetime(2026, 12, 30, 8, 0, 0, tzinfo=timezone.utc)
ENV = {
    "CLOUDFLARE_ACCOUNT_ID": "a" * 32,
    "CLOUDFLARE_TOKEN_SECRET": "cloudflare-observability-token",
    "WORKER_NAME": "dolphin-labs-prod",
    "RUM_HOST": "gamesworthwatching.com",
    "METRIC_WRITER_ROLE_ARN": "arn:aws:iam::111122223333:role/dolphin-speed-metrics-writer",
    "METRIC_NAMESPACE": "Dolphin/Speed",
    "METRIC_REGION": "us-west-1",
}


class TerraformGuardTests(unittest.TestCase):
    def test_strictly_one_way_management_to_dolphin_and_least_privilege(self):
        self.assertNotIn("aws_lambda_function_url", TF)
        self.assertNotIn("dolphin_account_id", TF)
        self.assertNotIn("aws_organizations_account.dolphin", TF)
        self.assertNotIn("dolphin_enabled", TF)
        self.assertIn('output_path = "${path.module}/.terraform/dolphin-speed-analytics.zip"', TF)
        self.assertIn("reserved_concurrent_executions = 1", TF)
        self.assertIn("maximum_retry_attempts = 0", TF)
        self.assertIn('principal     = "events.amazonaws.com"', TF)
        self.assertIn("source_arn    = aws_cloudwatch_event_rule.dolphin_speed_analytics.arn", TF)
        self.assertIn("provider             = aws.dolphin", TF)
        self.assertIn("Principal = { AWS = aws_iam_role.dolphin_speed_analytics.arn }", TF)
        self.assertIn('Action    = "cloudwatch:PutMetricData"', TF)
        self.assertIn('"cloudwatch:namespace" = local.dolphin_speed_analytics_namespace', TF)
        self.assertIn('Resource = aws_secretsmanager_secret.cloudflare_observability_token.arn', TF)
        self.assertIn('Action   = "secretsmanager:GetSecretValue"', TF)
        self.assertIn("Resource = aws_iam_role.dolphin_speed_metrics_writer.arn", TF)
        self.assertIn("aws_iam_role.dolphin_speed_analytics.arn", OBSERVABILITY_TF)
        self.assertNotRegex(OBSERVABILITY_TF, r"cloudflare_observability_readers\s*=\s*\[[^\]]*dolphin_speed_analytics")
        self.assertNotRegex(TF, r"cloudflare_account_token")
        self.assertIn('dolphin_speed_analytics_worker    = "dolphin-labs-prod"', TF)
        self.assertIn('dolphin_speed_analytics_rum_host  = "gamesworthwatching.com"', TF)
        self.assertIn('dolphin_speed_analytics_namespace = "Dolphin/Speed"', TF)

    def test_query_is_static_and_token_is_never_cached(self):
        self.assertIn("$acc:string!", mod.QUERY)
        self.assertIn("$worker:string!", mod.QUERY)
        self.assertIn("$host:string!", mod.QUERY)
        self.assertIn("$paths:[string!]", mod.QUERY)
        self.assertNotIn("gateway", mod.QUERY.lower())
        self.assertNotIn("_TOKEN_CACHE", PY_SRC)


class HandlerTests(unittest.TestCase):
    def test_builds_and_publishes_page_team_game_and_worker_metrics(self):
        seen = {}
        published = {}

        def fake_post(token, payload):
            seen["token"] = token
            seen["payload"] = payload
            return {
                "pages": [
                    {
                        "count": 120,
                        "dimensions": {"requestPath": "/"},
                        "quantiles": {"firstContentfulPaintP50": 632000, "firstContentfulPaintP90": 1320000},
                    },
                    {
                        "count": 0,
                        "dimensions": {"requestPath": "/nfl"},
                        "quantiles": {"firstContentfulPaintP50": 100000, "firstContentfulPaintP90": 200000},
                    },
                    {
                        "count": 10,
                        "dimensions": {"requestPath": "/unlisted"},
                        "quantiles": {"firstContentfulPaintP50": 100000, "firstContentfulPaintP90": 200000},
                    },
                ],
                "team": [{"count": 40, "quantiles": {"firstContentfulPaintP50": 748000, "firstContentfulPaintP90": 1344000}}],
                "game": [{"count": 20, "quantiles": {"firstContentfulPaintP50": 792000, "firstContentfulPaintP90": 4684000}}],
                "worker": [
                    {
                        "sum": {"requests": 185760},
                        "quantiles": {
                            "cpuTimeP50": 4252,
                            "cpuTimeP99": 896879,
                            "wallTimeP50": 20748,
                            "wallTimeP90": 489060,
                            "wallTimeP99": 2201452,
                        },
                    }
                ],
            }

        def fake_put(role_arn, region, namespace, metric_data):
            published["args"] = (role_arn, region, namespace)
            published["data"] = metric_data

        out = mod.handle(
            {},
            get_token=lambda sid: "tok-1",
            post_graphql=fake_post,
            put_metrics=fake_put,
            env=ENV,
            now=NOW,
        )
        self.assertEqual(out, {"dry_run": False, "from": "2026-12-30T04:00:00Z", "to": "2026-12-30T08:00:00Z", "metrics": 12, "published": 12})
        self.assertEqual(published["args"], (ENV["METRIC_WRITER_ROLE_ARN"], "us-west-1", "Dolphin/Speed"))
        by_key = {(m["MetricName"], m["Dimensions"][0]["Name"], m["Dimensions"][0]["Value"]): (m["Value"], m["Unit"]) for m in published["data"]}
        self.assertEqual(by_key[("VisitorFcpP50Ms", "Page", "home")], (632, "Milliseconds"))
        self.assertEqual(by_key[("VisitorFcpP90Ms", "Page", "home")], (1320, "Milliseconds"))
        self.assertEqual(by_key[("VisitorFcpP50Ms", "Page", "team")], (748, "Milliseconds"))
        self.assertEqual(by_key[("VisitorFcpP90Ms", "Page", "game")], (4684, "Milliseconds"))
        self.assertEqual(by_key[("WorkerRequests", "Worker", "dolphin-labs-prod")], (185760, "Count"))
        self.assertEqual(by_key[("WorkerCpuP99Ms", "Worker", "dolphin-labs-prod")], (897, "Milliseconds"))
        self.assertEqual(by_key[("WorkerWallP99Ms", "Worker", "dolphin-labs-prod")], (2201, "Milliseconds"))
        self.assertNotIn(("VisitorFcpP50Ms", "Page", "nfl"), by_key)
        self.assertEqual(seen["payload"]["variables"]["a"], "2026-12-30T04:00:00Z")
        self.assertEqual(seen["payload"]["variables"]["b"], "2026-12-30T08:00:00Z")

    def test_dry_run_skips_put_metrics_and_reads_rotated_token_every_call(self):
        tokens = iter(["first-token", "rotated-token"])
        seen_tokens = []
        called_put = []

        def fake_post(token, payload):
            seen_tokens.append(token)
            return {"pages": [], "team": [], "game": [], "worker": [{"sum": {"requests": 5}, "quantiles": {}}]}

        for _ in range(2):
            out = mod.handle(
                {"dry_run": True},
                get_token=lambda sid: next(tokens),
                post_graphql=fake_post,
                put_metrics=lambda *a: called_put.append(a),
                env=ENV,
                now=NOW,
            )
            self.assertEqual(out["published"], 0)
            self.assertEqual(out["metrics"], 1)
        self.assertEqual(seen_tokens, ["first-token", "rotated-token"])
        self.assertEqual(called_put, [])

    def test_rejects_invalid_env_configuration(self):
        for key, bad_val in (
            ("CLOUDFLARE_ACCOUNT_ID", "not-hex"),
            ("WORKER_NAME", "Bad Name!"),
            ("RUM_HOST", "evil host"),
            ("METRIC_WRITER_ROLE_ARN", "arn:aws:iam::111122223333:role/OrganizationAccountAccessRole"),
            ("METRIC_NAMESPACE", "Other/Namespace"),
            ("METRIC_REGION", "us_west_1"),
        ):
            bad_env = dict(ENV, **{key: bad_val})
            with self.assertRaises(RuntimeError, msg=key):
                mod.handle({}, get_token=lambda sid: "t", post_graphql=lambda t, p: {}, put_metrics=lambda *a: None, env=bad_env, now=NOW)


class PostGraphqlTests(unittest.TestCase):
    def test_http_error_never_leaks_token(self):
        secret = "cf-super-secret-token-value"
        err = urllib.error.HTTPError(mod.CF_GRAPHQL, 403, "Forbidden", {}, io.BytesIO(b"denied"))
        with mock.patch.object(mod.urllib.request, "urlopen", side_effect=err):
            with self.assertRaises(RuntimeError) as ctx:
                mod._post_graphql(secret, {"query": "q"})
        self.assertIn("HTTP 403", str(ctx.exception))
        self.assertNotIn(secret, str(ctx.exception))

    def test_handles_network_timeout_oversized_non_json_and_graphql_errors(self):
        with mock.patch.object(mod.urllib.request, "urlopen", side_effect=urllib.error.URLError("dns")):
            with self.assertRaisesRegex(RuntimeError, "network error"):
                mod._post_graphql("tok", {"query": "q"})

        with mock.patch.object(mod.urllib.request, "urlopen", side_effect=TimeoutError("timed out")):
            with self.assertRaisesRegex(RuntimeError, "read error: TimeoutError"):
                mod._post_graphql("tok", {"query": "q"})

        class FakeResp:
            def __init__(self, raw):
                self._raw = raw

            def read(self, n=-1):
                return self._raw[:n] if n >= 0 else self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with mock.patch.object(mod.urllib.request, "urlopen", return_value=FakeResp(b"x" * (mod.MAX_RESPONSE_BYTES + 1))):
            with self.assertRaisesRegex(RuntimeError, "too large"):
                mod._post_graphql("tok", {"query": "q"})

        with mock.patch.object(mod.urllib.request, "urlopen", return_value=FakeResp(b"not-json")):
            with self.assertRaisesRegex(RuntimeError, "non-JSON"):
                mod._post_graphql("tok", {"query": "q"})

        gql_err = json.dumps({"errors": [{"extensions": {"code": "auth"}}, "raw-err"]}).encode()
        with mock.patch.object(mod.urllib.request, "urlopen", return_value=FakeResp(gql_err)):
            with self.assertRaisesRegex(RuntimeError, "auth; raw-err"):
                mod._post_graphql("tok", {"query": "q"})

        missing = json.dumps({"data": {"viewer": {"accounts": []}}}).encode()
        with mock.patch.object(mod.urllib.request, "urlopen", return_value=FakeResp(missing)):
            with self.assertRaisesRegex(RuntimeError, "did not return the account"):
                mod._post_graphql("tok", {"query": "q"})


if __name__ == "__main__":
    unittest.main(buffer=True)
