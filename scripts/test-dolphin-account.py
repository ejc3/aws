#!/usr/bin/env python3
"""The Dolphin member account (dolphin-account.tf): its own OU at the org root, a root address read from the people/addresses
secret and never written in git, and guarded against being replaced, destroyed or closed from Terraform. Its bootstrap
(dolphin-bootstrap.tf): a protected state bucket and an apply role only nextjs-dev may assume, with nothing in this account
trusting the Dolphin account. Its sign-in (dolphin-identity-center.tf): the owner as administrator, Steve read-only with no
secret values, and Steve's user only once his address is in the people secret."""
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ACCOUNT = (ROOT / "dolphin-account.tf").read_text()
PEOPLE = (ROOT / "people.tf").read_text()
BOOT = (ROOT / "dolphin-bootstrap.tf").read_text()
IDC = (ROOT / "dolphin-identity-center.tf").read_text()


def block(text, header):
    m = re.search(re.escape(header) + r" \{\n.*?\n\}\n", text, re.S)
    assert m, header
    return m.group(0)


class DolphinAccountTests(unittest.TestCase):
    def test_its_own_ou_at_the_org_root(self):
        ou = block(ACCOUNT, 'resource "aws_organizations_organizational_unit" "dolphin"')
        self.assertIn('name      = "Dolphin"', ou)
        self.assertIn("parent_id = data.aws_organizations_organization.current.roots[0].id", ou)

    def test_the_account_is_guarded_and_never_closed_by_terraform(self):
        acct = block(ACCOUNT, 'resource "aws_organizations_account" "dolphin"')
        self.assertIn('name      = "dolphin"', acct)
        self.assertIn("parent_id = aws_organizations_organizational_unit.dolphin.id", acct)
        self.assertIn('role_name = "OrganizationAccountAccessRole"', acct)
        self.assertIn("close_on_deletion = false", acct)
        self.assertIn("prevent_destroy = true", acct)

    def test_the_root_address_comes_from_the_people_secret(self):
        acct = block(ACCOUNT, 'resource "aws_organizations_account" "dolphin"')
        self.assertIn("email     = local.dolphin_account_email", acct)
        self.assertRegex(PEOPLE, r"  dolphin_account_email\s+= nonsensitive\(local\.people\.dolphin_account\)")
        shape = block(PEOPLE, 'resource "terraform_data" "people_shape"')
        self.assertIn("can(local.people.dolphin_account)", shape)  # a missing key fails the plan, not the account
        self.assertIn("local.people.dolphin_account))", shape)  # and it must be one address
        self.assertNotIn("@", ACCOUNT)

    def test_the_org_trail_can_encrypt_its_events_without_the_account_being_trusted(self):
        mon = (ROOT / "security-monitoring.tf").read_text()
        # This list admits an account's principals to the Config bucket and key.
        ids = re.search(r"  security_account_ids\s*=\s*\[\n(.*?)\n  \]", mon, re.S)
        self.assertIsNotNone(ids)
        self.assertCountEqual([entry.strip() for entry in ids[1].split(",") if entry.strip()], [
            "data.aws_caller_identity.current.account_id",
            "aws_organizations_account.dev_staging[0].id",
        ])
        trail_key = block(mon, 'resource "aws_kms_key" "security_cloudtrail"')
        encryption = re.search(r'Sid\s*=\s*"CloudTrailEncryption"(.*?)\n      \}', trail_key, re.S)
        self.assertIsNotNone(encryption)
        self.assertRegex(encryption[1], r'Principal\s*=\s*\{\s*Service\s*=\s*"cloudtrail\.amazonaws\.com"\s*\}')
        self.assertRegex(encryption[1], r'Action\s*=\s*"kms:GenerateDataKey\*"')
        self.assertRegex(encryption[1], r'"aws:SourceArn"\s*=\s*local\.security_trail_arn')
        members = re.search(
            r'"kms:EncryptionContext:aws:cloudtrail:arn"\s*=\s*\[for account in '
            r'concat\(\s*local\.security_account_ids\s*,\s*\[([^\]]*)\]\s*\)\s*:\s*'
            r'"arn:aws:cloudtrail:\*:\$\{account\}:trail/\*"\s*\]',
            encryption[1],
        )
        self.assertIsNotNone(members)
        additions = [entry.strip() for entry in members[1].split(",") if entry.strip()]
        family_accounts = [
            "module.family_prod_account.account_id",
            "module.family_backup_account.account_id",
        ]
        # staging's account, for the events on its lock tables (family-key-locks.tf)
        staging = "module.family_account.account_id"
        self.assertCountEqual(additions, ["aws_organizations_account.dolphin.id", staging, *family_accounts])
        # The other use: security-alerts-notify matches the Dolphin id in events this account's own rules forward
        # (an administrator's copy of a member finding). A pattern, not a grant.
        self.assertIn("event_pattern = jsonencode({ account = concat(local.security_account_ids, [aws_organizations_account.dolphin.id]) })", mon)
        self.assertEqual(mon.count("aws_organizations_account.dolphin"), 2)
        for account in family_accounts:
            self.assertEqual(mon.count(account), 1)


class DolphinBootstrapTests(unittest.TestCase):
    def test_everything_in_the_dolphin_account_goes_through_the_org_access_role(self):
        prov = block(BOOT, 'provider "aws"')
        self.assertIn('alias  = "dolphin"', prov)
        self.assertIn('role_arn = "arn:aws:iam::${aws_organizations_account.dolphin.id}:role/OrganizationAccountAccessRole"', prov)
        for m in re.finditer(r'resource "(aws_[a-z0-9_]+)" "([a-z0-9_]+)" \{\n(.*?)\n\}\n', BOOT, re.S):
            kind, name, body = m.groups()
            if (kind, name) == ("aws_iam_role_policy", "nextjs_dev_dolphin_terraform"):
                self.assertNotIn("provider", body)  # the one management-account resource
            else:
                self.assertIn("provider = aws.dolphin", re.sub(r"\s+", " ", body), name)

    def test_the_state_bucket_is_protected_versioned_encrypted_and_private(self):
        self.assertIn('dolphin_state_bucket       = "dolphin-terraform-state-${aws_organizations_account.dolphin.id}"', BOOT)
        self.assertIn("prevent_destroy = true", block(BOOT, 'resource "aws_s3_bucket" "dolphin_terraform_state"'))
        self.assertIn('status = "Enabled"', block(BOOT, 'resource "aws_s3_bucket_versioning" "dolphin_terraform_state"'))
        self.assertIn('sse_algorithm = "AES256"', BOOT)
        pab = block(BOOT, 'resource "aws_s3_bucket_public_access_block" "dolphin_terraform_state"')
        for flag in ("block_public_acls", "ignore_public_acls", "block_public_policy", "restrict_public_buckets"):
            self.assertRegex(pab, flag + r"\s+= true")
        self.assertNotIn("aws_dynamodb_table", BOOT)  # S3 native locking

    def test_state_objects_are_for_the_appliers_only(self):
        pol = block(BOOT, 'resource "aws_s3_bucket_policy" "dolphin_terraform_state"')
        self.assertIn('"aws:SecureTransport" = "false"', pol)
        self.assertIn('Sid       = "StateObjectsForAppliersOnly"', pol)
        self.assertIn('"s3:GetObject"', pol)
        self.assertIn("ArnNotLike", pol)
        self.assertIn("local.dolphin_terraform_role_arn", pol)
        self.assertIn("local.dolphin_sso_admin_role_arns", pol)
        self.assertNotIn("ReadOnly", pol)

    def test_the_apply_role_trusts_exactly_nextjs_dev_and_fcvm_arm_and_lasts_an_hour(self):
        role = block(BOOT, 'resource "aws_iam_role" "dolphin_terraform"')
        self.assertIn('name                 = "dolphin-terraform"', role)
        self.assertIn("max_session_duration = 3600", role)
        self.assertEqual(role.count("Principal"), 2)
        self.assertIn("Principal = { AWS = aws_iam_role.nextjs_dev.arn }", role)
        # dev-server-role is fcvm-x86's too: only fcvm-arm's instance (owner, 2026-10-22).
        fcvm = role.split('Sid       = "FcvmArmOnly"', 1)[1]
        self.assertIn("Principal = { AWS = aws_iam_role.dev_server.arn }", fcvm)
        self.assertIn('"ec2:SourceInstanceARN" = local.constellation_applier_instance_arn', fcvm)
        self.assertIn('Action    = "sts:AssumeRole"', role)
        self.assertNotIn("Federated", role)  # no CI identity: GitHub never applies
        self.assertIn('policy_arn = "arn:aws:iam::aws:policy/AdministratorAccess"',
                      block(BOOT, 'resource "aws_iam_role_policy_attachment" "dolphin_terraform_admin"'))

    def test_fcvm_arm_may_assume_it_from_its_own_instance_only(self):
        grant = (ROOT / "constellation-account.tf").read_text().split('resource "aws_iam_policy" "dev_server_constellation_terraform"', 1)[1].split("\n}\n", 1)[0]
        stmt = grant.split('Sid       = "AssumeTheDolphinApplyRoleOnly"', 1)[1].split("}]", 1)[0]
        self.assertIn("Resource  = aws_iam_role.dolphin_terraform.arn", stmt)
        self.assertIn('"ec2:SourceInstanceARN" = local.constellation_applier_instance_arn', stmt)

    def test_nextjs_dev_may_assume_that_role_and_the_three_readers_and_nothing_else(self):
        pol = block(BOOT, 'resource "aws_iam_role_policy" "nextjs_dev_dolphin_terraform"')
        self.assertIn("role = aws_iam_role.nextjs_dev.id", pol)
        self.assertEqual(pol.count("Effect"), 2)
        self.assertEqual(re.findall(r"Action\s+= (.*)", pol), ['"sts:AssumeRole"'] * 2)
        self.assertEqual(re.findall(r"Resource\s+= (.*)", pol), ["aws_iam_role.dolphin_terraform.arn", "["])
        # The readers: these three names in the Dolphin account and no fourth.
        self.assertEqual(re.findall(r'^\s+"(arn:[^"]+)",$', pol, re.M), [
            "arn:aws:iam::${local.dolphin_account_id}:role/dolphin-ci-controller-read",
            "arn:aws:iam::${local.dolphin_account_id}:role/dolphin-read",
            "arn:aws:iam::${local.dolphin_account_id}:role/dolphin-ci-profiles-read",
        ])
        self.assertEqual(pol.count("role/"), 3)
        self.assertNotIn("*", pol)

    def test_nothing_in_the_management_account_trusts_the_dolphin_account(self):
        for path in ROOT.glob("*.tf"):
            if path.name in ("dolphin-bootstrap.tf", "dolphin-account.tf", "dolphin-identity-center.tf", "dolphin-security.tf"):
                continue
            if path.name == "security-monitoring.tf":  # the trail key's encryption context only, pinned above
                continue
            if path.name == "dolphin-costume-archive.tf":
                # A policy on the Dolphin account's archive bucket, and a role here that only the jumpbox takes: its trust
                # is pinned in test-dolphin-costume.py. The account's id appears in the buckets' names and the target only.
                text = path.read_text()
                self.assertEqual(text.count("aws_organizations_account.dolphin"), 1, path.name)
                self.assertEqual(text.count("local.dolphin_account_id"), 2, path.name)
                self.assertEqual(text.count("arn:aws:s3:::"), 2, path.name)
                self.assertNotIn("arn:aws:iam::", text, path.name)
                continue
            if path.name == "dolphin-region-scp.tf":
                # The SCP restricts the Dolphin account; its id appears only in the five inference-profile ARNs its deny
                # exempts (Haiku 5.5, Sonnet 5.5, Sonnet 5.6, Opus 5.6 and GPT-6.3 Astra, #1030, #1764), which grant the Dolphin account nothing here.
                text = path.read_text()
                self.assertEqual(text.count("aws_organizations_account.dolphin"), 5, path.name)
                self.assertIn('dolphin_haiku_profile_arn = "arn:aws:bedrock:us-west-2:${aws_organizations_account.dolphin.id}:inference-profile/', text)
                self.assertIn('dolphin_sonnet_profile_arn = "arn:aws:bedrock:us-west-2:${aws_organizations_account.dolphin.id}:inference-profile/', text)
                self.assertIn('dolphin_sonnet_56_profile_arn = "arn:aws:bedrock:us-west-2:${aws_organizations_account.dolphin.id}:inference-profile/', text)
                self.assertIn('dolphin_opus_56_profile_arn = "arn:aws:bedrock:us-west-2:${aws_organizations_account.dolphin.id}:inference-profile/', text)
                self.assertIn('dolphin_astra_63_profile_arn = "arn:aws:bedrock:us-west-2:${aws_organizations_account.dolphin.id}:inference-profile/', text)
                self.assertNotIn("local.dolphin_account_id", text, path.name)
                self.assertNotRegex(text, r'Principal|sts:AssumeRole|"Allow"', path.name)
                continue
            if path.name == "costume-copy-trial.tf":
                # The trial copy (#1212, temporary) makes nothing in the management account: every resource is in one of
                # the two member accounts. The id names its buckets there and that account's own administration role, and
                # holds the copying role to buckets of that account.
                text = path.read_text()
                made = re.findall(r'^resource "\S+" "\S+" \{\n\s+provider\s*= (\S+)$', text, re.M)
                self.assertEqual(len(made), len(re.findall(r"^(?:resource|data|module) ", text, re.M)), path.name)
                self.assertEqual(set(made), {"aws.constellation", "aws.dolphin"}, path.name)
                self.assertNotIn("aws_organizations_account.dolphin", text, path.name)
                self.assertEqual(text.count("local.dolphin_account_id"), 4, path.name)
                self.assertIn('Condition = { StringEquals = { "aws:ResourceAccount" = local.dolphin_account_id } }', text)
                continue
            if path.name in ("costume-accounts-stage-keys.tf", "costume-accounts-stage-mail.tf"):
                # Costume's keys, lock tables and mail role are in the Dolphin account. The id says where they are, and names that
                # account's own administration role and the tables for the trail. What the modules and mail guard make in the
                # management account are the account rules, which only refuse.
                text = path.read_text()
                self.assertEqual(text.count("local.dolphin_account_id"), {"costume-accounts-stage-keys.tf": 4, "costume-accounts-stage-mail.tf": 5}[path.name], path.name)
                self.assertNotIn("aws_organizations_account.dolphin", text, path.name)
                self.assertNotRegex(re.sub(r'"aws:PrincipalArn"', "", text), r'Principal|sts:AssumeRole|"Allow"', path.name)
                for kind, body in re.findall(r'^resource "(aws_\w+)" "\w+" \{\n(.*?)^\}', text, re.M | re.S):
                    if kind == "aws_organizations_policy":
                        self.assertIn('type        = "SERVICE_CONTROL_POLICY"', body, f"{path.name}: {kind}")
                    elif kind == "aws_organizations_policy_attachment":
                        self.assertIn("target_id = local.dolphin_account_id", body, f"{path.name}: {kind}")
                    else:
                        self.assertRegex(body, r"(?m)^  provider\s+= aws\.dolphin$", f"{path.name}: {kind}")
                continue
            if path.name == "lights-owners.tf":
                # The id is in the names of the two buckets of records there, once. What is allowed is allowed to Lights' own user and
                # job in the constellation account, by their own policies; in the management account everybody is only refused.
                text = path.read_text()
                self.assertEqual(text.count("local.dolphin_account_id"), 1, path.name)
                self.assertIn('site => "dolphin-lights-claims-${site}-${local.dolphin_account_id}" if on', text)
                self.assertNotRegex(text, r"aws_organizations_account\.dolphin|arn:aws:iam::|sts:AssumeRole|aws\.dolphin\b", path.name)
                for body in re.findall(r'^resource "\w+" "\w+" \{\n(.*?)^\}', text, re.M | re.S):
                    if re.search(r"(?m)^  provider\s+= aws\.constellation$", body):
                        self.assertNotIn("Principal", body, path.name)
                    else:
                        self.assertNotIn('"Allow"', body, path.name)
                continue
            text = path.read_text()
            self.assertNotIn("aws_organizations_account.dolphin", text, path.name)
            self.assertNotIn("local.dolphin_account_id", text, path.name)


class DolphinSecurityTests(unittest.TestCase):
    def test_alerts_policy_keeps_the_batch_publisher_and_notices_policy_the_config_rule_and_budgets(self):
        text = (ROOT / "dolphin-security.tf").read_text()
        for header, topic_name, sids in (
            ('resource "aws_sns_topic_policy" "dolphin_alerts"', "dolphin_alerts", {"__default_statement_ID", "BatchJobFailures"}),
            ('resource "aws_sns_topic_policy" "dolphin_notices"', "dolphin_notices",
             {"__default_statement_ID", "ConfigRecorderAlarm", "DolphinBudgets"}),
        ):
            topic = block(text, header)
            statements = dict(re.findall(r'\{\n\s*Sid\s*=\s*"([^"]+)"(.*?)\n      \}', topic, re.S))
            self.assertEqual(set(statements), sids, header)
            sources = {
                "ConfigRecorderAlarm": "aws_cloudwatch_event_rule.dolphin_config_recorder.arn",
                "BatchJobFailures": '"arn:aws:events:us-west-1:${data.aws_caller_identity.dolphin.account_id}:rule/dolphin-labs-podcast-whisper-failed"',
            }
            for sid, source in sources.items():
                if sid not in sids:
                    continue
                with self.subTest(sid=sid):
                    statement = statements[sid]
                    self.assertRegex(statement, r'Effect\s*=\s*"Allow"')
                    self.assertIn('Principal = { Service = "events.amazonaws.com" }', statement)
                    self.assertRegex(statement, r'Action\s*=\s*"sns:Publish"')
                    self.assertRegex(statement, r'Resource\s*=\s*data\.aws_sns_topic\.%s\.arn\n' % topic_name)
                    self.assertIn('Condition = { ArnEquals = { "aws:SourceArn" = ' + source + ' } }', statement)
                    self.assertEqual(statement.count('"aws:SourceArn"'), 1)
                    self.assertNotIn("*", statement)
                    self.assertNotRegex(statement, r'\b(?:ArnLike|StringLike)\b')

    def test_only_the_two_dolphin_budgets_can_publish(self):
        topic = block((ROOT / "dolphin-security.tf").read_text(),
                      'resource "aws_sns_topic_policy" "dolphin_notices"')
        statement = dict(re.findall(r'\{\n\s*Sid\s*=\s*"([^"]+)"(.*?)\n      \}', topic, re.S))["DolphinBudgets"]
        self.assertIn('Principal = { Service = "budgets.amazonaws.com" }', statement)
        self.assertRegex(statement, r'Action\s*=\s*"sns:Publish"')
        self.assertRegex(statement, r'Resource\s*=\s*data\.aws_sns_topic\.dolphin_notices\.arn\n')
        self.assertRegex(statement, r'StringEquals\s*=\s*\{ "aws:SourceAccount" = data\.aws_caller_identity\.dolphin\.account_id \}')
        self.assertRegex(statement, r'ArnEquals\s*=\s*\{ "aws:SourceArn" = local\.dolphin_budget_arns \}')
        self.assertNotIn("*", statement)
        self.assertNotIn("DolphinBudgets", block((ROOT / "dolphin-security.tf").read_text(),
                                                 'resource "aws_sns_topic_policy" "dolphin_alerts"'))

    def test_monitoring_grants_the_dolphin_account_nothing_here(self):
        text = (ROOT / "dolphin-security.tf").read_text()
        # The resource policies are in the Dolphin account, for its own services: the Config bucket's, and dolphin-alerts'
        # (its same-account default, the exact Config recorder and Batch failure rules, and its own budgets); the one role is this
        # account's own, trusted only by this account's EventBridge rule. The ninth is dolphin-alerts' statement for this
        # account's runner stall alarms (#1261), a publish INTO the Dolphin account by CloudWatch, pinned to this account
        # and those alarm ARNs: it gives the Dolphin account nothing here.
        self.assertEqual(text.count("Principal = "), 10)
        runner = text.split("dolphin_alerts_runner_statement = ")[1].split("\n}\n")[0]
        self.assertIn('Principal = { Service = "cloudwatch.amazonaws.com" }', runner)
        self.assertIn('"aws:SourceAccount" = data.aws_caller_identity.current.account_id', runner)
        self.assertIn('"aws:SourceArn" = local.runner_stall_alarm_arns', runner)
        self.assertEqual(text.count('resource "aws_iam_role" '), 1)
        role = block(text, 'resource "aws_iam_role" "dolphin_security_inspector"')
        self.assertNotIn("provider", role)
        self.assertIn('Principal = { Service = "events.amazonaws.com" }', role)
        self.assertIn('"aws:SourceAccount" = data.aws_caller_identity.current.account_id', role)
        self.assertEqual(text.count('resource "aws_s3_bucket_policy"'), 1)
        policy = block(text, 'resource "aws_s3_bucket_policy" "dolphin_security_config"')
        self.assertIn("provider = aws.dolphin\n", policy)
        self.assertEqual(policy.count("Principal = "), 3)
        self.assertEqual(text.count('resource "aws_sns_topic_policy"'), 2)
        topic = block(text, 'resource "aws_sns_topic_policy" "dolphin_alerts"')
        self.assertIn("provider = aws.dolphin\n", topic)
        self.assertEqual(topic.count("Principal = "), 2)
        self.assertIn('"AWS:SourceOwner" = data.aws_caller_identity.dolphin.account_id', topic)
        self.assertNotIn("current", topic)
        notices = block(text, 'resource "aws_sns_topic_policy" "dolphin_notices"')
        self.assertIn("provider = aws.dolphin\n", notices)
        self.assertEqual(notices.count("Principal = "), 3)
        self.assertIn('"AWS:SourceOwner" = data.aws_caller_identity.dolphin.account_id', notices)
        self.assertIn('"aws:SourceArn" = aws_cloudwatch_event_rule.dolphin_config_recorder.arn', notices)
        self.assertNotIn("current", notices)
        self.assertIn("provider    = aws.dolphin\n", block(text, 'resource "aws_cloudwatch_event_rule" "dolphin_config_recorder"'))
        for forbidden in ("aws_cloudwatch_event_bus_policy",
                          "aws_sqs_queue_policy", "aws_kms_key", "aws_lambda_permission"):
            self.assertNotIn('resource "' + forbidden, text)


class DolphinAlertEmailTests(unittest.TestCase):
    """dolphin-labs#6009: the owner's email on dolphin-alerts drops an alarm's first INSUFFICIENT_DATA to OK, and the
    plain-text notices, which a body filter would drop whole, publish to dolphin-notices, which is not filtered."""
    ALERTS = (ROOT / "dolphin-alerts.tf").read_text()

    @staticmethod
    def passes(policy, message):
        """SNS's MessageBody matching for the shapes this policy uses ($or of rules, each key of a rule required, as SNS
        ANDs the keys of one object); a body that is not JSON never matches a body policy, and anything-but never
        matches a key the body lacks."""
        try:
            body = json.loads(message)
        except ValueError:
            return False
        if not isinstance(body, dict):
            return False

        def key_matches(key, conditions):
            for condition in conditions:
                if "anything-but" in condition and key in body and body[key] != condition["anything-but"]:
                    return True
                if "exists" in condition and (key in body) == condition["exists"]:
                    return True
            return False
        return any(all(key_matches(k, c) for k, c in rule.items()) for rule in policy["$or"])

    def policy(self):
        subscription = block(self.ALERTS, 'resource "aws_sns_topic_subscription" "dolphin_alerts_owner"')
        self.assertRegex(subscription, r'filter_policy_scope\s*=\s*"MessageBody"')
        rules = []
        for line in re.findall(r'(?m)^\s*(\{ \w+ = \[\{.*\}\] \}),$', subscription):
            rule = {}
            for key, how, value in re.findall(r'(\w+) = \[\{ ("?[\w-]+"?) = ("?[\w-]+"?) \}\]', line):
                rule[key] = [{how.strip('"'): json.loads(value) if value in ("true", "false") else value.strip('"')}]
            rules.append(rule)
        self.assertEqual(len(rules), 3, subscription)
        return {"$or": rules}

    @staticmethod
    def alarm(old, new, name="dolphin-x-error-lines"):
        return json.dumps({"AlarmName": name, "OldStateValue": old, "NewStateValue": new, "StateChangeTime": "t"})

    def test_a_new_alarms_first_insufficient_data_to_ok_is_not_mailed(self):
        self.assertFalse(self.passes(self.policy(), self.alarm("INSUFFICIENT_DATA", "OK")))

    def test_every_alarm_and_every_recovery_is_mailed(self):
        policy = self.policy()
        for old, new in (("ALARM", "OK"), ("OK", "ALARM"), ("INSUFFICIENT_DATA", "ALARM"), ("ALARM", "INSUFFICIENT_DATA"),
                         ("OK", "INSUFFICIENT_DATA")):
            with self.subTest(old=old, new=new):
                self.assertTrue(self.passes(policy, self.alarm(old, new)))
        self.assertTrue(self.passes(policy, json.dumps({"detail-type": "an event"})))  # JSON that is not an alarm

    def test_the_hourly_alert_router_canary_is_not_mailed(self):
        # dolphin-aws supervisor.tf publishes it as an ALARM every hour once the supervisor runs (dolphin-labs#7252).
        policy = self.policy()
        for old, new in (("OK", "ALARM"), ("ALARM", "OK")):
            with self.subTest(old=old, new=new):
                self.assertFalse(self.passes(policy, self.alarm(old, new, name="dolphin-alerts-github-canary")))
        self.assertTrue(self.passes(policy, self.alarm("OK", "ALARM", name="dolphin-alerts-github-canary-x")))

    def test_the_supervisor_email_topic_mails_the_owner_unfiltered(self):
        # Its alert-router fallback is plain text (dolphin-aws lambda/supervisor.py _publish_direct_email).
        self.assertFalse(self.passes(self.policy(), "Resource alert-router entered INCIDENT"))
        topic = block(self.ALERTS, 'data "aws_sns_topic" "dolphin_supervisor_email"')
        self.assertRegex(topic, r'name\s*=\s*"dolphin-supervisor-email"')
        self.assertRegex(topic, r'provider\s*=\s*aws\.dolphin')
        subscription = block(self.ALERTS, 'resource "aws_sns_topic_subscription" "dolphin_supervisor_email_owner"')
        self.assertRegex(subscription, r'topic_arn\s*=\s*data\.aws_sns_topic\.dolphin_supervisor_email\.arn')
        self.assertRegex(subscription, r'protocol\s*=\s*"email"')
        self.assertRegex(subscription, r'endpoint\s*=\s*local\.browser_manager_owner')
        self.assertNotIn("filter_policy", subscription)

    def test_a_plain_text_notice_would_not_pass_the_filter_so_its_publishers_use_the_unfiltered_topic(self):
        self.assertFalse(self.passes(self.policy(), "AWS Budget Notification December 13, 2026"))
        security = (ROOT / "dolphin-security.tf").read_text()
        self.assertRegex(block(security, 'resource "aws_cloudwatch_event_target" "dolphin_config_recorder"'),
                         r'arn\s*=\s*data\.aws_sns_topic\.dolphin_notices\.arn')
        budgets = (ROOT / "dolphin-budgets.tf").read_text()
        self.assertEqual(budgets.count("subscriber_sns_topic_arns = [data.aws_sns_topic.dolphin_notices.arn]"), 3)
        self.assertNotIn("dolphin_alerts", budgets)
        topic = block(self.ALERTS, 'data "aws_sns_topic" "dolphin_notices"')
        self.assertRegex(topic, r'name\s*=\s*"dolphin-notices"')
        subscription = block(self.ALERTS, 'resource "aws_sns_topic_subscription" "dolphin_notices_owner"')
        self.assertRegex(subscription, r'topic_arn\s*=\s*data\.aws_sns_topic\.dolphin_notices\.arn')
        self.assertRegex(subscription, r'protocol\s*=\s*"email"')
        self.assertNotIn("filter_policy", subscription)


class DolphinIdentityCenterTests(unittest.TestCase):
    def test_the_owner_is_administrator_through_the_existing_permission_set(self):
        self.assertIn('data "aws_ssoadmin_permission_set" "administrator"', IDC)
        self.assertNotIn('resource "aws_ssoadmin_permission_set" "administrator"', IDC)  # read, never managed
        self.assertIn('attribute_value = "ejc3"', IDC)
        a = block(IDC, 'resource "aws_ssoadmin_account_assignment" "dolphin_owner_admin"')
        self.assertIn("permission_set_arn = data.aws_ssoadmin_permission_set.administrator.arn", a)
        self.assertIn("target_id          = aws_organizations_account.dolphin.id", a)

    def test_steve_is_read_only_for_eight_hours_and_reads_no_secret_value(self):
        ps = block(IDC, 'resource "aws_ssoadmin_permission_set" "dolphin_read_only"')
        self.assertIn('name             = "DolphinReadOnly"', ps)
        self.assertIn('session_duration = "PT8H"', ps)
        self.assertIn('managed_policy_arn = "arn:aws:iam::aws:policy/ReadOnlyAccess"', IDC)
        self.assertEqual(IDC.count("aws_ssoadmin_managed_policy_attachment"), 1)
        inline = block(IDC, 'resource "aws_ssoadmin_permission_set_inline_policy" "dolphin_read_only"')
        self.assertNotIn('"Allow"', inline)
        for action in ("secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue", "ssm:GetParameter", "kms:Decrypt", "s3:GetObject",
                       "lambda:GetFunction", "lambda:GetFunctionConfiguration", "ecs:DescribeTaskDefinition",
                       "ec2:DescribeInstanceAttribute", "ec2:GetLaunchTemplateData"):
            self.assertIn('"%s"' % action, inline)
        self.assertIn("${local.dolphin_state_bucket}/*", inline)

    def test_steves_user_and_assignment_wait_for_his_address(self):
        self.assertIn('dolphin_steve_email = nonsensitive(try(tostring(local.people.dolphin_steve), ""))', IDC)
        self.assertIn("user_name         = local.dolphin_steve_email", block(IDC, 'resource "aws_identitystore_user" "dolphin_steve"'))
        for header in ('resource "aws_identitystore_user" "dolphin_steve"',
                       'resource "aws_ssoadmin_account_assignment" "dolphin_steve_read_only"'):
            self.assertIn('count             = local.dolphin_steve_email == "" ? 0 : 1'.replace("             ", " " * (13 if "user" in header else 14)), block(IDC, header))
        a = block(IDC, 'resource "aws_ssoadmin_account_assignment" "dolphin_steve_read_only"')
        self.assertIn("permission_set_arn = aws_ssoadmin_permission_set.dolphin_read_only.arn", a)
        self.assertIn("target_id          = aws_organizations_account.dolphin.id", a)
        self.assertNotIn("administrator", a)
        self.assertNotIn("@", re.sub(r'regex\("[^"]*"', "", IDC))  # no address, only the shape check

    def test_steve_is_assigned_to_nothing_but_the_dolphin_account(self):
        targets = re.findall(r"target_id\s+= (.+)", IDC)
        self.assertEqual(set(targets), {"aws_organizations_account.dolphin.id"})


class StarterCheckoutTests(unittest.TestCase):
    """nextjs-dev clones dolphin-aws for skevh and ejc3, and the rendered setup script stays valid bash."""

    SETUP = (ROOT / "nextjs-user-data.tf").read_text()

    def test_both_accounts_get_the_dolphin_aws_checkout(self):
        repos = re.search(r"  nextjs_user_repos = \{\n(.*?)\n  \}\n", self.SETUP, re.S).group(1)
        for user in ("skevh", "ejc3"):
            self.assertRegex(repos, r'%s\s+= \[[^\]]*"dolphin-labs-hq/dolphin-aws"' % user)

    def test_the_clone_loop_is_bash_not_a_nested_template_loop(self):
        # A template for-loop nested in the per-user case arm welds one repository's `fi` onto the next one's `if`
        # (the ~ markers eat the newline): `fi        if` is a syntax error, and setup-sync refuses the whole script.
        start = self.SETUP.index('    case "$u" in\n%{~for ru, rl in local.nextjs_user_repos~}')
        end = self.SETUP.index("    esac\n", start)
        arm = self.SETUP[start:end]
        self.assertEqual(arm.count("%{~for"), 1, "only the per-user loop may be a template loop")
        self.assertIn('${ru}) starter_repos="${join(" ", rl)}" ;;', arm)
        loop = self.SETUP[end:self.SETUP.index("    done\n", end)]
        self.assertIn("for repo in $starter_repos; do", loop)
        self.assertIn('gh repo clone "$repo" "/home/$u/$${repo##*/}"', loop)
        self.assertIn('    starter_repos=""\n    case "$u" in', self.SETUP)  # set -u: defined for every user

    def test_container_provision_treats_failed_starter_clone_as_non_fatal(self):
        # A pending org invite or scoped gh token must not set FAILED=1 in provision and stall host setup-sync.
        provision = (ROOT / "scripts" / "nextjs-ct" / "ct" / "provision").read_text()
        m = re.search(r"for repo in \$\(cfg --arg u \"\$U\" '\.users\[\$u\]\.repos\[\]\?'\); do\n(.*?)\n  done", provision, re.S)
        self.assertIsNotNone(m, "expected starter repo clone loop in provision")
        body = m.group(1)
        self.assertIn('gh repo clone "$repo" "$H/${repo##*/}"', body)
        self.assertNotIn("warn ", body)
        self.assertIn("WARNING: could not clone $repo for $U", body)


if __name__ == "__main__":
    unittest.main(buffer=True)
