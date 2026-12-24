#!/usr/bin/env python3
"""Where Family's test inbox is (family-stage-test-inbox.tf): outside Family's accounts, with no way into them.

Family's accounts keep no copy of mail, and their daily look reports every receiving rule it finds there
(family-watch-accounts.tf, scripts/family-watch-accounts.py). This holds that the inbox asks for no exception to
either: it is made in the dev-staging account, nothing else receives mail, no organisation rule or daily look of
Family's reaches that account, and nothing of the inbox names a Family account.
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INBOX = (ROOT / "family-stage-test-inbox.tf").read_text()
MODULE = (ROOT / "modules/family-test-inbox/main.tf").read_text()
WATCH = (ROOT / "family-watch-accounts.tf").read_text()


def code(text):
    return "\n".join(line.split("#")[0] for line in text.splitlines())


def blocks(text, start):
    """Each block of `text` whose first line matches `start`, to the brace that closes it at the margin."""
    return re.findall(rf"^(?:{start})[^\n]*\{{\n.*?^\}}", text, re.M | re.S)


FILES = {p: code(p.read_text()) for p in [*ROOT.glob("*.tf"), *ROOT.glob("modules/*/*.tf")]}


class PlaceTests(unittest.TestCase):
    def test_the_inbox_is_in_the_dev_staging_account(self):
        [module] = blocks(code(INBOX), 'module "family_stage_test_inbox"')
        self.assertRegex(module, r"aws = aws\.staging\b")
        self.assertRegex(module, r"account_id\s*=\s*aws_organizations_account\.dev_staging\[0\]\.id")

    def test_the_inbox_and_its_reader_name_no_family_account(self):
        [module] = blocks(code(INBOX), 'module "family_stage_test_inbox"')
        for text in (module, code(MODULE)):
            self.assertNotRegex(text, r"aws\.family|module\.family_\w*account|family_github")

    def test_family_s_account_holds_a_recipient_s_verification_and_nothing_else(self):
        found = re.findall(r'^resource "(\w+)" "\w+" \{\n(?:(?!^\}).)*?provider\s*=\s*aws\.family\b', code(INBOX), re.M | re.S)
        self.assertEqual(found, ["aws_sesv2_email_identity", "aws_sesv2_email_identity_policy"])
        self.assertNotRegex(code(INBOX), r'resource "aws_iam_|family_github|family_account\.account_id\}:role/')

    def test_nothing_sends_from_the_domain(self):
        [policy] = blocks(code(INBOX), 'resource "aws_sesv2_email_identity_policy"')
        for words in ('Effect    = "Deny"', 'Action    = ["ses:SendEmail", "ses:SendRawEmail", "ses:SendTemplatedEmail", "ses:SendBulkTemplatedEmail"]',
                      'StringNotLike = { "ses:FromAddress" = "*@${local.family_email_sender.domain}" }',
                      "arn:aws:iam::${module.family_account.account_id}:root"):
            self.assertIn(words, policy)
        self.assertNotIn('"Allow"', policy)
        for path, text in FILES.items():
            self.assertNotRegex(text, r'from\w*\s*=\s*"[^"]*@(\$\{local\.family_stage_test_inbox\.domain\}|family-test\.)', path.name)

    def test_only_this_module_receives_mail_and_it_is_used_once(self):
        receiving = [p for p, t in FILES.items() if re.search(r'resource "aws_ses_(active_)?receipt_', t)]
        self.assertEqual([p.relative_to(ROOT).as_posix() for p in receiving], ["modules/family-test-inbox/main.tf"])
        uses = [p for p, t in FILES.items() if re.search(r'source\s*=\s*"\./modules/family-test-inbox"', t)]
        self.assertEqual([p.name for p in uses], ["family-stage-test-inbox.tf"])

    def test_no_organisation_rule_reaches_that_account(self):
        """Only as far as this repository shows: a rule made by hand is for whoever applies to look for."""
        for path, text in FILES.items():
            for block in blocks(text, 'resource "aws_organizations_policy_attachment"'):
                if "ai_services_opt_out" not in block:  # no service control policy: it refuses nothing
                    self.assertNotRegex(block, r"dev_staging|organizational_unit\.sandbox|roots\[0\]", f"{path.name}: {block}")

    def test_only_the_retired_role_and_this_reader_trust_dev_staging_s_github_sign_in(self):
        """It is the recovery account too: a new role that GitHub can take there is a decision of its own."""
        uses = sorted((path.name, line.strip()) for path, text in FILES.items() for line in text.splitlines()
                      if "aws_iam_openid_connect_provider.github_staging" in line)
        self.assertEqual([(name, line.split("=")[0].strip()) for name, line in uses],
                         [("dev-staging-bootstrap.tf", "Principal"), ("family-stage-test-inbox.tf", "oidc_provider_arn")])

    def test_the_reader_can_only_read_its_bucket_and_is_watched(self):
        module = code(MODULE)
        self.assertRegex(module, r"permissions_boundary\s*=\s*aws_iam_policy\.reader_most\.arn")
        self.assertIn("role/family-stage-test-inbox-reader", code(INBOX))
        monitoring = FILES[ROOT / "security-monitoring.tf"]
        staging = blocks(monitoring, r'module "security_staging_\w+"')
        self.assertEqual(len(staging), 17)  # every region the account is watched in
        for block in staging:
            self.assertRegex(block, r"watched_role_arns\s*=\s*local\.security_watched_staging_roles")
        region = FILES[ROOT / "modules/security-region/main.tf"]
        [rule] = blocks(region, 'resource "aws_cloudwatch_event_rule" "watched_role"')
        self.assertIn("ENABLED_WITH_ALL_CLOUDTRAIL_MANAGEMENT_EVENTS", rule)

    def test_family_s_daily_look_reads_family_s_accounts_only(self):
        [readers] = re.findall(r"^  family_watch_mail_readers = \{\n(.*?)^  \}", code(WATCH), re.M | re.S)
        self.assertEqual(set(re.findall(r"module\.(\w+)\.account_id", readers)), {"family_prod_account", "family_account"})


if __name__ == "__main__":
    unittest.main()
