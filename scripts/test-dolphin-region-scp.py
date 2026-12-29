#!/usr/bin/env python3
"""dolphin-region-scp.tf: the Dolphin OU, and only it, cannot use regions dolphin-security.tf does not monitor."""
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCP = (ROOT / "dolphin-region-scp.tf").read_text()
ORG = (ROOT / "security-organization.tf").read_text()
SEC = (ROOT / "dolphin-security.tf").read_text()
ALL = "\n".join(p.read_text() for p in ROOT.glob("*.tf"))


def block(kind, name, text=SCP):
    m = re.search(r'^resource "%s" "%s" \{\n(.*?)^\}' % (kind, name), text, re.M | re.S)
    assert m, (kind, name)
    return m.group(1)


class DolphinRegionScpTests(unittest.TestCase):
    def test_the_policy_types_are_the_three_and_none_is_lost(self):
        types = re.search(r"enabled_policy_types\s*=\s*\[(.*?)\]", ORG).group(1)
        self.assertEqual(re.findall(r'"([A-Z_]+)"', types), ["AISERVICES_OPT_OUT_POLICY", "RESOURCE_CONTROL_POLICY", "SERVICE_CONTROL_POLICY"])

    def test_resource_control_policies_are_only_where_they_have_been_reviewed(self):
        # One on the root or on an OU would reach every project. This does not try to read Terraform: the words, or a
        # policy whose type is not written out, may be in these files alone. A file is added here in the change that
        # brings its policy, with a test of its own that it names one account and only that account's resources.
        reviewed = {"security-organization.tf", "dolphin-costume-archive.tf", "modules/family-key-locks/main.tf",
                    "modules/family-recovery-key/main.tf", "lights-prod-guard.tf"}
        # dolphin-costume-archive.tf: test-dolphin-costume.py; lights-prod-guard.tf: test-lights-prod-guard.py
        texts = {str(p.relative_to(ROOT)): p.read_text() for pattern in ("*.tf", "*.tf.json", "*.tfvars", "*.tfvars.json")
                 for p in ROOT.rglob(pattern) if ".terraform" not in p.parts}
        self.assertEqual({name for name, text in texts.items() if re.search("resource_control_policy", text, re.I)}, reviewed)
        # and that file only turns the kind on
        code = re.sub(r"#.*", "", texts["security-organization.tf"])
        self.assertEqual(len(re.findall("resource_control_policy", code, re.I)), 1)
        self.assertRegex(code, r'enabled_policy_types\s*=\s*\[[^\]]*"RESOURCE_CONTROL_POLICY"')
        for name, text in texts.items():
            policies = len(re.findall(r"\baws_organizations_policy\b(?!\s*\.)[\"\s]+[\w\"-]+\s*\{", text))
            written = len(re.findall(r"^\s*type\s*=\s*\"[A-Z_]+_POLICY\"\s*$", text, re.M))
            self.assertEqual(policies, written, f"{name}: each organization policy has its type written out, on a line of its own")

    def test_attached_to_the_dolphin_ou_and_nowhere_else(self):
        att = block("aws_organizations_policy_attachment", "dolphin_region_deny")
        self.assertIn("target_id = aws_organizations_organizational_unit.dolphin.id", att)
        scp_attachments = re.findall(r'policy_id\s*=\s*aws_organizations_policy\.dolphin_region_deny\.id', ALL)
        self.assertEqual(len(scp_attachments), 1)
        self.assertNotIn("roots[0]", att)
        self.assertNotIn("dev_staging", att)

    def test_regions_are_exactly_the_monitored_ones(self):
        self.assertRegex(SCP, r'StringNotEquals\s*=\s*\{ "aws:RequestedRegion" = local\.dolphin_security_regions \}')
        regions = re.findall(r'"([a-z]{2}-[a-z]+-\d)"', re.search(r"dolphin_security_regions = \[(.*?)\]", SEC).group(1))
        self.assertEqual(regions, ["us-west-1", "us-west-2", "us-east-1"])

    def test_deny_with_global_services_exempt_and_regional_ones_not(self):
        policy = block("aws_organizations_policy", "dolphin_region_deny")
        self.assertIn('type        = "SERVICE_CONTROL_POLICY"', policy)
        self.assertRegex(SCP, r'Effect\s*=\s*"Deny"')
        self.assertRegex(SCP, r"NotAction\s*=\s*local\.dolphin_region_scp_global_actions")
        actions = re.findall(r'^\s+"([a-z0-9-]+:[A-Za-z*]+)",$', SCP, re.M)
        for needed in ("iam:*", "sts:*", "organizations:*", "sso:*", "identitystore:*", "sso-oauth:*", "signin:*",
                       "cloudfront:*", "route53:*", "support:*", "health:*", "billing:*"):
            self.assertIn(needed, actions)
        for regional in ("ec2:*", "s3:*", "lambda:*", "kms:*", "config:*", "guardduty:*", "acm:*", "bedrock:*", "wafv2:*"):
            self.assertNotIn(regional, actions)

    def test_buckets_cannot_be_created_in_another_region_through_an_allowed_endpoint(self):
        self.assertRegex(SCP, r'Action\s*=\s*"s3:CreateBucket"')
        self.assertRegex(SCP, r'StringNotEquals\s*=\s*\{ "s3:LocationConstraint" = local\.dolphin_security_regions \}')
        self.assertRegex(SCP, r'Null\s*=\s*\{ "s3:LocationConstraint" = "false" \}')

    def test_cross_region_copies_from_an_allowed_region_are_denied(self):
        stmt = SCP[SCP.index('"DenyCrossRegionCopies"'):]
        stmt = stmt[:stmt.index("},")]
        for action in ("ecr:PutReplicationConfiguration", "s3:PutReplicationConfiguration",
                       "secretsmanager:ReplicateSecretToRegions", "kms:ReplicateKey", "backup:StartCopyJob", "lambda:EnableReplication*",
                       "cloudformation:CreateStackInstances", "dynamodb:CreateTableReplica"):
            self.assertIn('"%s"' % action, stmt)
        self.assertNotIn("Condition", stmt)

    def test_the_account_cannot_leave_the_organization_and_shed_the_policy(self):
        self.assertRegex(SCP, r'Action\s*=\s*"organizations:LeaveOrganization"')

    def test_no_principal_is_exempt(self):
        # A role-name exemption is a bypass: an administrator in the Dolphin account can rewrite that role's trust.
        self.assertNotIn("aws:PrincipalARN", SCP)
        self.assertNotIn("aws:PrincipalArn", SCP)
        self.assertNotRegex(SCP, r"ArnNotLike|StringNotLike")
        # The one ARN condition is the inference profiles', never a principal's.
        self.assertEqual(re.findall(r"ArnNotEquals = \{ \"([^\"]+)\"", SCP), ["bedrock:InferenceProfileArn"])

    def test_only_the_named_profiles_called_in_us_west_2_are_routed_outside(self):
        self.assertIn('ArnNotEquals = { "bedrock:InferenceProfileArn" = [local.dolphin_haiku_profile_arn, local.dolphin_sonnet_profile_arn, local.dolphin_sonnet_56_profile_arn, local.dolphin_opus_56_profile_arn, local.dolphin_astra_63_profile_arn] }', SCP)
        self.assertIn('dolphin_haiku_profile_arn = "arn:aws:bedrock:us-west-2:${aws_organizations_account.dolphin.id}:inference-profile/${local.bedrock_haiku_profile}"', SCP)
        self.assertIn('dolphin_sonnet_profile_arn = "arn:aws:bedrock:us-west-2:${aws_organizations_account.dolphin.id}:inference-profile/us.anthropic.claude-sonnet-5-5"', SCP)
        self.assertIn('dolphin_sonnet_56_profile_arn = "arn:aws:bedrock:us-west-2:${aws_organizations_account.dolphin.id}:inference-profile/us.anthropic.claude-sonnet-5-6"', SCP)
        self.assertIn('dolphin_opus_56_profile_arn = "arn:aws:bedrock:us-west-2:${aws_organizations_account.dolphin.id}:inference-profile/us.anthropic.claude-opus-5-6"', SCP)
        self.assertIn('dolphin_astra_63_profile_arn = "arn:aws:bedrock:us-west-2:${aws_organizations_account.dolphin.id}:inference-profile/us.openai.gpt-6.3-astra"', SCP)
        # Only those five profiles, each pinned to us-west-2 and the Dolphin account: no wildcard region or account.
        self.assertEqual(len(re.findall(r"dolphin_\w+_profile_arn = ", SCP)), 5)
        self.assertNotRegex(SCP, r"inference-profile/\*|bedrock:\*:")
        # The exception sits in the region statement only; no other statement gains a Bedrock carve-out.
        self.assertEqual(SCP.count("bedrock:InferenceProfileArn"), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
