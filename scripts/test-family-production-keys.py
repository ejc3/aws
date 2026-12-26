#!/usr/bin/env python3
"""Production's keys, the locks on them, the key service's sign-ins and the store for the copies (family-key-broker.tf, family-key-locks.tf, family-identity-prod.tf, family-production-restores.tf),
planned together exactly as they stand, with production's two accounts and stand-ins for the rest. And whether those accounts' own rules let the applying role make each of them: a refusal
would stop an apply halfway, with keys that can't be taken back. No credentials, no call."""

import base64
import importlib.util
import json
from pathlib import Path
import re
import shutil
import unittest

ROOT = Path(__file__).resolve().parent.parent


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


production = load("production_restores", "scripts/test-family-production-restores.py")
broker = load("key_broker", "scripts/test-family-key-broker.py")
PROD, BACKUP, MAIN = production.PROD, production.BACKUP, production.MAIN
PARTS = (*production.PARTS, "family-key-broker.tf", "family-key-locks.tf", "family-identity-prod.tf", "family-production-accounts.tf")
MODULES = ("app-account", "family-key-broker", "family-key-locks", "family-identity-mail")
APPLIER = "FamilyAccountBootstrapRole"


def rest():
    """What the rest of the repository gives them. The two accounts are the real module, so that what they allow is what stands here."""
    text = production.REST
    for name in ("family_backup_account", "family_prod_account"):
        text, n = re.subn(r'module "%s" \{.*\}\n' % name, "", text)
        assert n == 1, name
    for name in ("family_primary_region", "family_key_broker_federation", "family_production_appliers", "people"):  # these files have their own
        text, n = re.subn(r"(?m)^  %s\s+= .*\n" % name, "", text)
        assert n == 1, name
    text = text.replace("configuration_aliases = [aws.family, aws.family_backup]", "configuration_aliases = [aws.family, aws.family_second, aws.family_backup, aws.family_prod, aws.family_prod_recovery]")
    text = text.replace('resource "aws_organizations_organization" "security" {}', 'resource "aws_organizations_organization" "security" {}\nresource "aws_kms_key" "security_cloudtrail" {}\ndata "aws_vpc" "selected" {}')
    actions = re.search(r"  dolphin_region_scp_global_actions = \[\n.*?\n  \]\n", (ROOT / "dolphin-region-scp.tf").read_text(), re.S)[0]
    return text + '''
variable "enable_jumpbox" { default = true }
variable "enable_jumpbox_2" { default = true }
variable "cloudflare_account_id" { default = "00000000000000000000000000000000" }
variable "family_production_email_enabled" { default = true }
variable "family_backup_alerts_enabled" { default = true }
resource "aws_iam_role" "jumpbox_admin" {
  count              = 1
  name               = "example-jumpbox"
  assume_role_policy = "{}"
}
resource "aws_instance" "jumpbox" {
  count         = 1
  ami           = "ami-00000000000000000"
  instance_type = "t4g.nano"
}
resource "aws_instance" "jumpbox_2" {
  count         = 1
  ami           = "ami-00000000000000000"
  instance_type = "t4g.nano"
}
resource "aws_sesv2_email_identity" "family_production_test_inbox_recipient" {
  count          = 1
  provider       = aws.family_prod
  email_identity = "family-smoke.example.com"
}
module "family_production_email" {
  count  = 1
  source = "./stand-ins/email"
}
module "family_key_broker_stage_off" {
  for_each = {}
  source   = "./stand-ins/email"
}
locals {
  people = { family_account = "a@example.com", family_prod_account = "b@example.com", family_backup_account = "c@example.com" }
  family_production_tunnel_enabled = false
  family_production_api_host       = "api.example.com"
  family_production_sync_host      = "live.example.com"
  family_production_sender         = { domain = "example.com", zone_id = "00000000000000000000000000000000", from_local_part = "example", manage_mail_from_dns = false }
  family_backup_storage_enabled    = true
  family_backup_ledger_enabled     = true
''' + actions + '''}
output "account_rules" {
  value = base64encode(jsonencode({ production = module.family_prod_account.every_rule, backup = module.family_backup_account.every_rule }))
}
'''


EMAIL = '''output "configuration_set" {
  value = { name = "example", arn = "arn:aws:ses:us-west-1:%s:configuration-set/example" }
}
''' % PROD
# What each kind of resource needs at Amazon to be made, tagged and read back, by the ends of the Terraform kinds. Whatever has no line here fails the test.
MAKES = {
    "aws_iam_openid_connect_provider": ["iam:CreateOpenIDConnectProvider", "iam:TagOpenIDConnectProvider", "iam:GetOpenIDConnectProvider"], "aws_iam_role": ["iam:CreateRole", "iam:TagRole", "iam:GetRole", "iam:UpdateAssumeRolePolicy"],
    "aws_iam_role_policy": ["iam:PutRolePolicy", "iam:GetRolePolicy"], "aws_kms_key": ["kms:CreateKey", "kms:TagResource", "kms:DescribeKey", "kms:GetKeyPolicy", "kms:GetKeyRotationStatus", "kms:ListResourceTags"],
    "aws_kms_replica_key": ["kms:CreateKey", "kms:TagResource", "kms:DescribeKey", "kms:GetKeyPolicy", "kms:GetKeyRotationStatus", "kms:ListResourceTags"], "aws_kms_alias": ["kms:CreateAlias", "kms:ListAliases"],
    "aws_dynamodb_table": ["dynamodb:CreateTable", "dynamodb:DescribeTable", "dynamodb:DescribeContinuousBackups", "dynamodb:DescribeTimeToLive", "dynamodb:ListTagsOfResource", "dynamodb:TagResource"],
    "aws_dynamodb_resource_policy": ["dynamodb:PutResourcePolicy", "dynamodb:GetResourcePolicy"], "aws_sns_topic": ["sns:CreateTopic", "sns:TagResource", "sns:GetTopicAttributes", "sns:SetTopicAttributes", "sns:ListTagsForResource"],
    "aws_sns_topic_subscription": ["sns:Subscribe", "sns:GetSubscriptionAttributes"], "aws_cloudwatch_event_rule": ["events:PutRule", "events:DescribeRule", "events:TagResource", "events:ListTagsForResource"],
    "aws_cloudwatch_event_target": ["events:PutTargets", "events:ListTargetsByRule"], "aws_cloudwatch_metric_alarm": ["cloudwatch:PutMetricAlarm", "cloudwatch:DescribeAlarms", "cloudwatch:TagResource", "cloudwatch:ListTagsForResource"],
}
SECOND = {"replica", "find_replica", "guard_replica", "second"}  # by their names in the modules: in the recovery Region


class Keys(production.Together):
    @classmethod
    def setUpClass(cls):
        mocks = production.MOCK
        for alias, account in (("family_second", BACKUP), ("family_prod", PROD), ("family_prod_recovery", PROD)):
            region = "us-west-2" if alias != "family_prod" else "us-west-1"
            mocks += '''
mock_provider "aws" {
  alias = "%s"
  mock_data "aws_caller_identity" { defaults = { account_id = "%s", arn = "arn:aws:sts::%s:assumed-role/%s/example" } }
  mock_data "aws_region" { defaults = { region = "%s", name = "%s" } }
}
''' % (alias, account, account, APPLIER, region, region)
        production.MOCK, cls.before = mocks, production.MOCK
        cls.addClassCleanup(setattr, production, "MOCK", cls.before)
        production.MODULES, cls.modules = (*production.MODULES, *MODULES), production.MODULES
        cls.addClassCleanup(setattr, production, "MODULES", cls.modules)
        super().setUpClass()

    @classmethod
    def set(cls, alerts=True, people=None, stands=True):
        (cls.here / "stand-ins/email").mkdir(parents=True, exist_ok=True)
        (cls.here / "stand-ins/email/main.tf").write_text(EMAIL)
        # The two accounts are there long since: their numbers are known at the plan.
        account = cls.here / "modules/app-account/account.tf"
        text = (ROOT / "modules/app-account/account.tf").read_text().replace("aws_organizations_account.this.id", "local.known")
        account.write_text(text + '''
locals { known = { family-prod = "%s", family-backup = "%s" }[var.app] }
output "every_rule" {
  value = concat([aws_organizations_policy.guardrails.content], aws_organizations_policy.recovery[*].content, aws_organizations_policy.recovery_ledger[*].content)
}
''' % (PROD, BACKUP))
        # The sending address is there before, with the three words that a stand-in doesn't have.
        mail = cls.here / "modules/app-account/email.tf"
        mail.write_text(re.sub(r"aws_sesv2_email_identity\.sender\[0\]\.dkim_signing_attributes\[0\]\.tokens\[count\.index\]", "count.index", (ROOT / "modules/app-account/email.tf").read_text()))
        for name in PARTS:
            text = (ROOT / name).read_text()
            if name == "family-production-accounts.tf":
                text = re.sub(r'(?ms)^(?:provider "aws"|import) \{\n.*?^\}\n', "", text)
            if name == "family-key-broker.tf":
                text = re.sub(r'(?ms)^module "family_key_broker_stage" \{\n.*?^\}\n', "", text).replace('try(module.family_key_broker_stage["stage"].broker, null)', "null")
            if name == "family-key-locks.tf":
                text = re.sub(r'(?ms)^module "family_key_locks_stage" \{\n.*?^\}\n', "", text).replace('try(module.family_key_locks_stage["stage"].locks, null)', "null")
            if name == "family-recovery-key.tf":  # staging's store and place aren't in this plan
                text, n = re.subn(r"(?m)^(      enabled   = )(?:true|false)\b", r"\1false", text)
                assert n == 1
            (cls.here / name).write_text(text)
        (cls.here / "rest.tf").write_text(rest())

    def test_what_stands_there_is_one_plan_and_no_rule_of_the_accounts_refuses_it(self):
        good, says = self.plan()
        self.assertTrue(good, says[-4000:])
        made = self.added(says)
        ours = {one for one in made if re.match(r'(module\.family_(key_broker|key_locks|identity_mail)_prod\["prod"\]\.|aws_\w+\.family_prod_key_alarm|aws_iam_openid_connect_provider\.family_prod_copier|module\.family_key_copies_prod\["prod"\]\.aws_iam_role(_policy)?\.copier)', one)}
        self.assertGreater(len(ours), 40)
        rules = [(account, json.loads(rule)) for account, texts in json.loads(base64.b64decode(re.search(r'account_rules\s+= "([A-Za-z0-9+/=]+)"', says)[1])).items() for rule in texts]
        self.assertEqual([account for account, _ in rules].count("production"), 3)
        asked = 0
        for one in sorted(ours):
            kind, name = re.search(r"(?:^|\.)(aws_\w+)\.(\w+)(?:\[|$)", one).groups()
            if kind.startswith("aws_organizations_"):
                continue  # made in the main account
            account = "backup" if "copier" in name else "production"
            region = "us-east-1" if kind.startswith("aws_iam_") else "us-west-2" if name in SECOND else "us-west-1"  # AWS counts IAM's calls as made there
            table = f"arn:aws:dynamodb:{region}:{PROD}:table/family-prod-key-locks"
            for action in MAKES[kind]:
                request = {"aws:RequestedRegion": region, "aws:PrincipalArn": f"arn:aws:iam::{PROD if account == 'production' else BACKUP}:role/{APPLIER}"}
                if action == "kms:CreateKey" and region == "us-west-2":
                    request["kms:MultiRegionKeyType"] = "REPLICA"
                for where, rule in rules:
                    if where == account:
                        self.assertNotEqual(broker.decide(rule, request["aws:PrincipalArn"], action, resource=table if "dynamodb" in action else "*", extra=request), "Deny", (one, action, region))
                asked += 1
        self.assertGreater(asked, 100)
        # and the check itself sees a refusal: a key of its own there, and any other table
        there = {"aws:RequestedRegion": "us-west-2"}
        refused = lambda action, resource="*", **more: any(broker.decide(rule, f"arn:aws:iam::{PROD}:role/{APPLIER}", action, resource=resource, extra={**there, **more}) == "Deny" for where, rule in rules if where == "production")
        self.assertTrue(refused("kms:CreateKey", **{"kms:MultiRegionKeyType": "PRIMARY"}))
        self.assertTrue(refused("dynamodb:CreateTable", f"arn:aws:dynamodb:us-west-2:{PROD}:table/another"))
        self.assertTrue(refused("sns:CreateTopic"))


for name in [name for name in dir(Keys) if name.startswith("test_") and name not in vars(Keys)]:
    setattr(Keys, name, None)  # the others are production-restores' own
del production.Together


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
