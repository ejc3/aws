#!/usr/bin/env python3
"""Tests for dolphin-speed-analytics.tf and scripts/dolphin-speed-analytics.py (offline)."""
from datetime import datetime, timezone
import importlib.util
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "dolphin-speed-analytics.tf").read_text()
OBSERVABILITY_TF = (ROOT / "cloudflare-observability.tf").read_text()

spec = importlib.util.spec_from_file_location("dolphin_speed_analytics", ROOT / "scripts/dolphin-speed-analytics.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

NOW = datetime(2026, 12, 30, 8, 0, 0, tzinfo=timezone.utc)
ENV = {
    "CLOUDFLARE_ACCOUNT_ID": "a" * 32,
    "CLOUDFLARE_TOKEN_SECRET": "cloudflare-observability-token",
    "WORKER_NAME": "dolphin-labs-prod",
    "RUM_HOST": "gamesworthwatching.com",
}


class TerraformGuardTests(unittest.TestCase):
    def test_lambda_is_narrow_and_only_dolphin_reconcile_may_invoke(self):
        self.assertNotIn("aws_lambda_function_url", TF)
        self.assertIn('principal     = "arn:aws:iam::${local.dolphin_account_id}:role/dolphin-reconcile"', TF)
        self.assertIn('action        = "lambda:InvokeFunction"', TF)
        self.assertIn("reserved_concurrent_executions = 5", TF)
        self.assertIn('Resource = aws_secretsmanager_secret.cloudflare_observability_token.arn', TF)
        self.assertIn('Action   = "secretsmanager:GetSecretValue"', TF)
        self.assertIn("aws_secretsmanager_secret_policy.cloudflare_observability_token", TF)
        self.assertIn("aws_iam_role.dolphin_speed_analytics.arn", OBSERVABILITY_TF)
        self.assertNotRegex(TF, r'cloudflare_account_token')
        self.assertIn('dolphin_speed_analytics_worker   = "dolphin-labs-prod"', TF)
        self.assertIn('dolphin_speed_analytics_rum_host = "gamesworthwatching.com"', TF)


class HandlerValidationTests(unittest.TestCase):
    def test_valid_worker_query_executes_hardcoded_script_filter(self):
        seen = {}

        def fake_post(token, payload):
            seen["token"] = token
            seen["payload"] = payload
            return {"workersInvocationsAdaptive": [{"sum": {"requests": 42}, "quantiles": {"cpuTimeP50": 1000}}]}

        out = mod.handle(
            {"query": "worker", "from": "2026-12-30T04:00:00Z", "to": "2026-12-30T08:00:00Z"},
            get_token=lambda sid: "secret-tok",
            post_graphql=fake_post,
            env=ENV,
            now=NOW,
        )
        self.assertEqual(out, {"workersInvocationsAdaptive": [{"sum": {"requests": 42}, "quantiles": {"cpuTimeP50": 1000}}]})
        self.assertIn('scriptName:"dolphin-labs-prod"', seen["payload"]["query"])
        self.assertNotIn("gateway", seen["payload"]["query"].lower())
        self.assertEqual(seen["payload"]["variables"], {"a": "2026-12-30T04:00:00Z", "b": "2026-12-30T08:00:00Z", "acc": "a" * 32})

    def test_valid_rum_query_executes_hardcoded_host_filter(self):
        seen = {}

        def fake_post(token, payload):
            seen["payload"] = payload
            return {"rumPerformanceEventsAdaptiveGroups": [{"count": 5, "dimensions": {"requestPath": "/"}, "quantiles": {"firstContentfulPaintP50": 500000}}]}

        out = mod.handle(
            {"query": "rum", "from": "2026-12-30T04:00:00Z", "to": "2026-12-30T08:00:00Z", "paths": ["/", "/nfl"]},
            get_token=lambda sid: "secret-tok",
            post_graphql=fake_post,
            env=ENV,
            now=NOW,
        )
        self.assertEqual(len(out["rumPerformanceEventsAdaptiveGroups"]), 1)
        self.assertIn('requestHost:"gamesworthwatching.com"', seen["payload"]["query"])
        self.assertEqual(seen["payload"]["variables"]["paths"], ["/", "/nfl"])

    def test_rejects_disallowed_queries_extra_keys_and_bad_ranges(self):
        bad_events = [
            "not-a-dict",
            {"query": "gateway", "from": "2026-12-30T04:00:00Z", "to": "2026-12-30T08:00:00Z"},
            {"query": "worker", "from": "2026-12-30T04:00:00Z", "to": "2026-12-30T08:00:00Z", "scriptName": "other"},
            {"query": "worker", "from": "2026-12-30T08:00:00Z", "to": "2026-12-30T04:00:00Z"},
            {"query": "worker", "from": "2026-12-28T04:00:00Z", "to": "2026-12-30T08:00:00Z"},
            {"query": "worker", "from": "2026-11-01T00:00:00Z", "to": "2026-11-01T04:00:00Z"},
            {"query": "worker", "from": "2026-12-30T04:00:00+00:00", "to": "2026-12-30T08:00:00Z"},
            {"query": "worker", "from": "2026-12-30T04:00:00Z", "to": "2026-12-30T08:00:00Z", "paths": ["/"]},
            {"query": "rum", "from": "2026-12-30T04:00:00Z", "to": "2026-12-30T08:00:00Z"},
            {"query": "rum", "from": "2026-12-30T04:00:00Z", "to": "2026-12-30T08:00:00Z", "paths": []},
            {"query": "rum", "from": "2026-12-30T04:00:00Z", "to": "2026-12-30T08:00:00Z", "paths": ["no-leading-slash"]},
            {"query": "rum", "from": "2026-12-30T04:00:00Z", "to": "2026-12-30T08:00:00Z", "paths": ["/../etc/passwd"]},
            {"query": "rum", "from": "2026-12-30T04:00:00Z", "to": "2026-12-30T08:00:00Z", "paths": [f"/p{i}" for i in range(101)]},
            {"query": "rum", "from": "2026-12-30T04:00:00Z", "to": "2026-12-30T08:00:00Z", "paths": ["/"], "host": "evil.com"},
        ]
        for ev in bad_events:
            with self.assertRaises(ValueError, msg=repr(ev)):
                mod.validate_event(ev, now=NOW)


if __name__ == "__main__":
    unittest.main(buffer=True)
