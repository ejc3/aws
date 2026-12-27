#!/usr/bin/env python3
"""dolphin-flags-stop.tf: the key that can only stop a feature flag (dolphin-labs#11391). One an environment, read by
administration and the owner's own container session alone, and each read from a dev container told. How the loaders carry
it is tested with them (test-dolphin-maps-prod.py for production's, test-workers-stage-secrets.py for staging's)."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def code(text):
    """Without comment lines."""
    return re.sub(r"(?m)^\s*#.*$", "", text)


FILES = {p.name: code(p.read_text()) for p in ROOT.glob("*.tf")}
TF = FILES["dolphin-flags-stop.tf"]
ALL = "\n".join(FILES.values())


def block(kind, name, text=TF):
    m = re.search(r'^resource "%s" "%s" \{\n(.*?)^\}' % (kind, name), text, re.M | re.S)
    assert m, (kind, name)
    return m.group(1)


class StopKeyTests(unittest.TestCase):
    def test_each_environment_has_its_own_key(self):
        self.assertIn('dolphin_flags_stop_environments = toset(["production", "staging"])', TF)
        self.assertIn("for_each = local.dolphin_flags_stop_environments", block("random_password", "dolphin_flags_stop"))
        self.assertIn("random_password.dolphin_flags_stop[each.key].result",
                      block("aws_secretsmanager_secret_version", "dolphin_flags_stop"))

    def test_the_key_goes_to_its_worker_and_the_owners_container_and_nowhere_else(self):
        # One secret per environment in this (management) account alone: never copied into the Dolphin account
        # (where fcvm-metal-arm can assume dolphin-terraform).
        self.assertEqual(ALL.count("random_password.dolphin_flags_stop["), 1)
        self.assertNotIn("aws.dolphin", TF)
        self.assertNotIn("dolphin_maps_moderation_admins", TF)
        self.assertNotIn("dolphin_flags_stop", FILES["dolphin-labs-stage-fantasy.tf"])
        self.assertNotIn("github_", TF)
        self.assertNotIn("dev_server", TF)
        self.assertNotIn('output "', TF)

    def test_only_the_owners_session_and_administration_may_read_it(self):
        policy = block("aws_secretsmanager_secret_policy", "dolphin_flags_stop")
        allow, deny = policy.split('Effect    = "Deny"')
        self.assertIn('Condition = { StringEquals = { "aws:userid" = local.stage_workers_owner_session_id } }', allow)
        self.assertIn('Action    = ["secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue"]', deny)
        self.assertIn('ArnNotLike      = { "aws:PrincipalArn" = local.games_mp_admin_principals }', deny)
        self.assertIn('StringNotEquals = { "aws:userid" = local.stage_workers_owner_session_id }', deny)
        self.assertIn("depends_on = [aws_secretsmanager_secret_policy.dolphin_flags_stop]",
                      block("aws_secretsmanager_secret_version", "dolphin_flags_stop"))

    def test_each_read_from_a_dev_container_is_told(self):
        rule = block("aws_cloudwatch_event_rule", "dolphin_flags_stop_read")
        # A read is a read-only management event: a rule that is only ENABLED never sees one.
        self.assertIn('"ENABLED_WITH_ALL_CLOUDTRAIL_MANAGEMENT_EVENTS"', rule)
        self.assertIn('eventName         = ["GetSecretValue"]', rule)
        self.assertIn('wildcard = "*${local.dolphin_flags_stop_prefix}/*"', rule)
        self.assertIn("sessionIssuer = { arn = [aws_iam_role.nextjs_dev.arn] }", rule)
        # A refused read is told too: nothing asks for a read without an error.
        self.assertNotIn("errorCode", rule)
        self.assertIn("aws_sns_topic.cost_alerts.arn", block("aws_cloudwatch_event_target", "dolphin_flags_stop_read"))
        self.assertIn("aws_cloudwatch_event_rule.dolphin_flags_stop_read.arn", FILES["cost-alerts.tf"])


if __name__ == "__main__":
    unittest.main(buffer=True)
