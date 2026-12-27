#!/usr/bin/env python3
"""family-identity-mail.tf: the staging identity service's mails go to the test inbox alone and with a set of their own, whose sending
begins off, is left alone by every apply, and is turned on and off by one role that can do nothing else.

What the role's policy says is tested in modules/family-identity-mail/tests, and AWS's own simulator is asked in each plan.

Run from the repo root:  python3 -S -B scripts/test-family-identity-mail.py
"""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
TF = (ROOT / "family-identity-mail.tf").read_text()
PARITY = (ROOT / "nextjs-dev-fcvm-parity.tf").read_text()


def block(kind, name, text=TF):
    found = re.search(r'^%s "%s" \{\n(.*?)^\}' % (re.escape(kind), re.escape(name)), text, re.M | re.S)
    assert found, (kind, name)
    return found[1]


class Sending(unittest.TestCase):
    def test_it_begins_off_and_no_apply_turns_it_on_or_off(self):
        made = block('resource "aws_sesv2_configuration_set"', "family_identity_stage")
        self.assertRegex(made, r"sending_options \{\n\s+sending_enabled = false\n\s+\}")
        self.assertRegex(made, r"ignore_changes = \[sending_options, delivery_options\]")  # the switch and Amazon's own answer, nothing else
        self.assertNotIn("sending_enabled = true", TF)

    def test_it_is_a_set_of_its_own_and_the_only_one_the_role_may_use(self):
        self.assertIn('configuration_set_name = "family-stage-identity"', TF)
        used = block("module", "family_identity_mail_stage")
        self.assertRegex(used, r"configuration_set_arn = aws_sesv2_configuration_set\.family_identity_stage\[each\.key\]\.arn\n")
        self.assertRegex(used, r"only_to\s+= local\.family_stage_test_inbox\.domain\n")

    def test_there_is_no_such_role_where_a_mail_that_names_no_set_would_go(self):
        self.assertIn("family_identity_mail = var.family_staging_alerts_enabled && var.family_staging_sign_in_events_enabled ? module.family_key_broker_stage : {}\n", TF)

    def test_each_plan_asks_aws_what_the_role_may_send(self):
        asks = dict(re.findall(r"^    (\w+)\s+= \{ may = (true|false),", TF, re.M))
        self.assertEqual(asks, {"test_inbox": "true", "stranger": "false", "both": "false", "lookalike": "false", "nobody": "false", "other_set": "false"})
        asked = block('data "aws_iam_principal_policy_simulation"', "family_identity_mail")
        self.assertIn("condition     = self.all_allowed == each.value.may", asked)
        self.assertIn("depends_on = [module.family_identity_mail_stage]", asked)  # after the policy is there


class Counting(unittest.TestCase):
    def test_the_first_complaint_and_two_bounces_in_an_hour_are_told(self):
        self.assertRegex(TF, r'complained = \{ metric = "Complaint", count = 1, minutes = 5,')
        self.assertRegex(TF, r'bounced\s+= \{ metric = "Bounce", count = 2, minutes = 60,')
        self.assertIn('matching_event_types = ["BOUNCE", "COMPLAINT"]', TF)
        alarm = block('resource "aws_cloudwatch_metric_alarm"', "family_identity_mail")
        self.assertIn("aws_sesv2_configuration_set.family_identity_stage", alarm)
        self.assertIn("alarm_actions       = [module.family_staging_alerts[0].ingress_topic_arn]", alarm)


class Switch(unittest.TestCase):
    def test_the_role_turns_one_sets_sending_and_nothing_else(self):
        given = block('resource "aws_iam_role_policy"', "family_identity_mail_switch")
        self.assertEqual(re.findall(r"Action\s+= (.*)", given), ['["ses:GetConfigurationSet", "ses:PutConfigurationSetSendingOptions"]'])
        self.assertEqual(re.findall(r"Resource\s+= (.*)", given), ["aws_sesv2_configuration_set.family_identity_stage[each.key].arn"])

    def test_only_the_owners_session_on_the_dev_box_takes_it(self):
        trust = block('resource "aws_iam_role"', "family_identity_mail_switch")
        self.assertRegex(trust, r"Principal = \{ AWS = aws_iam_role\.nextjs_dev\.arn \}\n\s+Action\s+= \"sts:AssumeRole\"\n"
                                r'\s+Condition = \{ StringEquals = \{ "aws:userid" = local\.family_apple_owner_session \} \}')
        self.assertEqual(trust.count("Sid"), 1)
        self.assertRegex(PARITY, r'Sid      = "FamilyStageMailSwitch"\n\s+Effect   = "Allow"\n\s+Action   = "sts:AssumeRole"\n'
                                 r'\s+Resource = "arn:aws:iam::\$\{module\.family_account\.account_id\}:role/family-stage-identity-mail-switch"\n')

    def test_production_has_none(self):
        checked = sorted(ROOT.glob("family-*prod*.tf"))
        self.assertIn(ROOT / "family-identity-prod.tf", checked)
        for path in checked:
            self.assertNotIn("PutConfigurationSetSendingOptions", path.read_text(), path.name)
        self.assertNotIn("PutConfigurationSetSendingOptions", (ROOT / "modules/family-identity-mail/main.tf").read_text())


if __name__ == "__main__":
    unittest.main(buffer=True)
