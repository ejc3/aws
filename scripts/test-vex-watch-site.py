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
    def test_urls_open_only_behind_access(self):
        # Step 3 of the ORDER, after step 2 applied: the URL is on, and only for a Worker Access covers (the
        # subdomain resource exists only for a Worker with an id, and depends on the Access application).
        self.assertRegex(TF, r'\{ name = "vex-watch", id = "[0-9a-f]{32}", urls = true \}')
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

    def test_owner_email_is_its_own_key_read_from_people_addresses(self):
        # The Worker lets this address delete anyone's upload (dolphin-labs#5672); it must be the owner alone.
        kv = block("cloudflare_workers_kv", "vex_watch_owner_email")
        self.assertIn('key_name     = "owner-email"', kv)
        self.assertIn("value        = sensitive(local.people.owner)", kv)
        self.assertIn("cloudflare_workers_kv_namespace.vex_watch_config.id", kv)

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

    def test_bindings_are_published_for_the_deploying_box_and_hold_no_secret(self):
        version = block("aws_secretsmanager_secret_version", "vex_watch_bindings")
        for key in ("kv_namespace_id", "access_aud", "access_issuer", "media_bucket"):
            self.assertIn(key, version)
        # Not the people list, and not the agents' service token.
        self.assertNotIn("vex_watch_people", version)
        self.assertNotIn("client_secret", version)
        grant = (ROOT / "constellation-account.tf").read_text()
        stmt = grant.split('Sid    = "ReadTheMiniSshTokens"', 1)[1].split("}, {", 1)[0]
        self.assertIn("aws_secretsmanager_secret.vex_watch_bindings.arn", stmt)

    def test_the_reconciliation_token_reads_through_the_readers_list_and_its_value_goes_to_dolphin_only(self):
        # Access admits it, beside the people and the agents.
        app = block("cloudflare_zero_trust_access_application", "vex_watch")
        self.assertIn("cloudflare_zero_trust_access_policy.vex_watch_reconcile.id", app)
        policy = block("cloudflare_zero_trust_access_policy", "vex_watch_reconcile")
        self.assertIn('decision         = "non_identity"', policy)
        self.assertIn("cloudflare_zero_trust_access_service_token.vex_watch_reconcile.id", policy)
        # The Worker lets a service token read only with its client id in service-readers: this token's, and never the
        # agents' (which reaches /health alone).
        kv = block("cloudflare_workers_kv", "vex_watch_service_readers")
        self.assertIn('key_name     = "service-readers"', kv)
        self.assertIn("value        = cloudflare_zero_trust_access_service_token.vex_watch_reconcile.client_id", kv)
        self.assertNotIn("vex_watch_agents", kv)
        # Its value is written to the Dolphin account's container alone, never to this account or the bindings.
        version = block("aws_secretsmanager_secret_version", "vex_watch_reconcile")
        self.assertIn("provider  = aws.dolphin", version)
        self.assertIn("count     = local.vex_watch_reconcile_secret_ready ? 1 : 0", version)
        self.assertIn('vex_watch_reconcile_secret = "vex-watch/reconcile-access"', TF)
        self.assertNotIn("vex_watch_reconcile", block("aws_secretsmanager_secret_version", "vex_watch_bindings"))
        self.assertNotRegex(TF, r'resource "aws_secretsmanager_secret" "vex_watch_reconcile"')


if __name__ == "__main__":
    unittest.main(buffer=True)
