#!/usr/bin/env python3
"""family-identity-rehearsal.tf: Family's rehearsal directory is off until it is switched on, has one address with all of it behind Access but the
two documents AWS reads, admits its own token and never our agents', and shares nothing with staging's."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "family-identity-rehearsal.tf").read_text()
CODE = "\n".join(l for l in TF.splitlines() if not l.lstrip().startswith("#"))
OTHERS = "\n".join(p.read_text() for p in sorted(ROOT.glob("*.tf")) if p.name != "family-identity-rehearsal.tf")


def block(kind, name):
    m = re.search(r'^resource "%s" "%s" \{\n(.*?)^\}' % (kind, name), CODE, re.M | re.S)
    assert m, (kind, name)
    return m.group(1)


class RehearsalTests(unittest.TestCase):
    def test_every_resource_is_made_only_when_it_is_switched_on(self):
        self.assertRegex(CODE, r"family_identity_rehearsal_on = local\.family_identity_rehearsal\.enabled \? 1 : 0")
        blocks = re.findall(r'^resource "(\w+)" "(\w+)" \{\n(.*?)^\}', CODE, re.M | re.S)
        self.assertGreater(len(blocks), 15)
        for kind, name, body in blocks:
            self.assertRegex(body, r"count\s+= local\.family_identity_rehearsal_on|for_each\s+= local\.family_identity_rehearsal_environments", (kind, name))
        self.assertIn("family_identity_rehearsal_environments = local.family_identity_rehearsal.enabled ? {", CODE)

    def test_only_the_two_federation_documents_skip_the_sign_in(self):
        paths = re.search(r"family_identity_rehearsal_public_paths = \[(.*?)\]", CODE, re.S).group(1)
        self.assertEqual(re.findall(r'"([^"]*)"', paths), ["aws-federation/.well-known/jwks.json", "aws-federation/.well-known/openid-configuration"])
        self.assertEqual(len(re.findall(r'decision\s*= "bypass"', CODE)), 1)
        self.assertEqual(CODE.count("family_identity_rehearsal_federation[0].id"), 1)
        self.assertNotIn("*", block("cloudflare_zero_trust_access_application", "family_identity_rehearsal_federation"))

    def test_the_host_is_protected_before_it_is_routed_and_admits_only_the_owner_and_its_own_token(self):
        host = block("cloudflare_zero_trust_access_application", "family_identity_rehearsal_host")
        policies = re.findall(r"id = cloudflare_zero_trust_access_policy\.(\w+)(?:\[0\])?\.id", host)
        self.assertEqual(policies, ["cc_games_allowed", "family_identity_rehearsal"])
        self.assertIn("cloudflare_zero_trust_access_application.family_identity_rehearsal_host", block("cloudflare_workers_custom_domain", "family_identity_rehearsal"))
        off = block("cloudflare_workers_script_subdomain", "family_identity_rehearsal")
        self.assertRegex(off, r"enabled\s+= false")
        self.assertRegex(off, r"previews_enabled = false")
        # its token opens nothing else, and nothing here opens staging's
        # (family-rehearsal-mail.tf names the workflow's environment, which is no token)
        self.assertNotIn("family_identity_rehearsal[0]", OTHERS.replace("github_repository_environment.family_identity_rehearsal[0]", ""))
        self.assertNotIn("family_identity_stage", CODE)
        self.assertNotIn("family-identity-stage", CODE)

    def test_one_workflow_on_main_reads_one_secret(self):
        role = block("aws_iam_role", "family_identity_rehearsal_fill")
        for says in ("environment:family-identity-rehearsal", "refs/heads/main", ".github/workflows/family-identity-rehearsal.yml@refs/heads/main"):
            self.assertIn(says, role)
        self.assertNotIn("StringLike", role)
        policy = block("aws_iam_role_policy", "family_identity_rehearsal_fill")
        self.assertEqual(re.findall(r'Action\s+= (.*)', policy), ['"secretsmanager:GetSecretValue"'])
        self.assertIn("aws_secretsmanager_secret.family_identity_rehearsal_fill[0].arn", policy)

    def test_nothing_waits_when_it_goes(self):
        for name in ("family_identity_rehearsal", "family_identity_rehearsal_fill"):
            self.assertRegex(block("aws_secretsmanager_secret", name), r"recovery_window_in_days = 0")
        self.assertNotIn("prevent_destroy", CODE)


if __name__ == "__main__":
    unittest.main()
