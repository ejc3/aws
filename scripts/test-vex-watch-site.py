#!/usr/bin/env python3
"""vex-watch-site.tf: a private site that shows minors. Pins what keeps it private and what keeps the apply possible."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "vex-watch-site.tf").read_text()


def block(kind, name):
    start = TF.index(f'resource "{kind}" "{name}" {{')
    depth = 0
    for i, ch in enumerate(TF[start:], start):
        depth += ch == "{"
        depth -= ch == "}"
        if depth == 0 and ch == "}":
            return TF[start:i + 1]
    raise AssertionError(name)


class VexWatchTests(unittest.TestCase):
    def test_nothing_is_reachable_until_access_covers_the_worker(self):
        # Step 2 of the ORDER: the Worker's id (32 hex) with its URLs still off. Turning urls on is step 3,
        # its own change once this has applied.
        self.assertRegex(TF, r'\{ name = "vex-watch", id = "(|[0-9a-f]{32})", urls = false \}')
        self.assertIn('w.name => w if w.id != ""', TF)
        app = block("cloudflare_zero_trust_access_application", "vex_watch")
        self.assertIn('type      = "worker"', app)
        sub = block("cloudflare_workers_script_subdomain", "vex_watch")
        self.assertIn("previews_enabled = false", sub)
        self.assertIn("cloudflare_zero_trust_access_application.vex_watch", sub)

    def test_the_people_list_is_read_from_people_addresses_never_written_here(self):
        self.assertIn("try(nonsensitive(local.people.vex_watch), [])", TF)
        self.assertNotRegex(TF, r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[a-z]{2,}")
        self.assertIn("value = sensitive(join(\",\", local.vex_watch_people))", TF)

    def test_media_bucket_has_no_public_address(self):
        self.assertIn("enabled     = false", block("cloudflare_r2_managed_domain", "vex_watch_media"))
        self.assertNotIn("cloudflare_r2_custom_domain", TF)

    def test_agent_token_read_is_pinned_to_fcvm_arm_and_never_on_the_full_role(self):
        # dev-server-role's inline policies are at IAM's 10,240-character limit: another one fails the apply.
        self.assertNotRegex(TF, r'resource "aws_iam_role_policy" "[^"]*"\s*\{[^}]*aws_iam_role\.dev_server')
        policy = block("aws_secretsmanager_secret_policy", "vex_watch_agent_access")
        # A secret's policy refuses non-aws:/secretsmanager: condition keys (MalformedPolicyDocumentException).
        self.assertNotIn("ec2:", policy)
        self.assertNotIn('"Allow"', policy)
        self.assertIn('Effect    = "Deny"', policy)
        self.assertIn("concat(local.games_mp_admin_principals, [aws_iam_role.dev_server.arn])", policy)
        # The allow is in the managed policy, pinned to fcvm-metal-arm's instance (fcvm-metal-x86 shares the role).
        grant = (ROOT / "constellation-account.tf").read_text()
        stmt = grant.split('Sid    = "ReadTheMiniSshTokens"', 1)[1].split("}, {", 1)[0]
        self.assertIn("aws_secretsmanager_secret.vex_watch_agent_access.arn", stmt)
        self.assertIn('Condition = { StringEquals = { "ec2:SourceInstanceARN" = local.constellation_applier_instance_arn } }',
                      stmt)

if __name__ == "__main__":
    unittest.main(buffer=True)
