#!/usr/bin/env python3
"""dev-ai-services.tf: the ElevenLabs key readable only by the administration set and the
two dev roles; Stability shares the same existing attachment. Offline."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "dev-ai-services.tf").read_text()


def block(kind, name):
    matches = re.findall(r'^(?:resource|data) "%s" "%s" \{\n.*?^\}' % (kind, name), TF, re.S | re.M)
    assert len(matches) == 1, "%s.%s expected 1 declaration, found %d" % (kind, name, len(matches))
    return matches[0]


class ElevenLabsSecretTests(unittest.TestCase):
    def test_the_value_is_never_in_terraform(self):
        # It reaches Vercel through state (a data source), never through the configuration.
        self.assertNotIn('resource "aws_secretsmanager_secret_version"', TF)
        self.assertNotRegex(TF, r"sk_[0-9a-f]{20,}")

    def test_the_games_get_it_server_side(self):
        env = block("vercel_project_environment_variable", "elevenlabs_api_key")
        self.assertIn('key        = "ELEVENLABS_API_KEY"', env)
        self.assertIn("value      = data.aws_secretsmanager_secret_version.elevenlabs_api_key.secret_string", env)
        self.assertIn("sensitive  = true", env)
        self.assertIn('target     = ["production", "preview"]', env)
        self.assertNotIn("NEXT_PUBLIC", env)

    def test_the_resource_policy_denies_everyone_but_admins_and_the_two_dev_roles(self):
        policy = block("aws_secretsmanager_secret_policy", "elevenlabs_api_key")
        self.assertIn('Effect    = "Deny"', policy)
        self.assertIn('"aws:PrincipalArn" = concat(local.games_mp_admin_principals, local.elevenlabs_readers)', policy)
        self.assertIn("elevenlabs_readers = [aws_iam_role.dev_server.arn, aws_iam_role.nextjs_dev.arn]", TF)

    def test_the_dev_roles_read_this_secret_only(self):
        doc = block("aws_iam_policy_document", "elevenlabs_read")
        self.assertIn('actions   = ["secretsmanager:GetSecretValue"]', doc)
        self.assertIn("resources = [aws_secretsmanager_secret.elevenlabs_api_key.arn]", doc)
        attach = block("aws_iam_role_policy_attachment", "elevenlabs_read")
        self.assertIn("{ dev_server = aws_iam_role.dev_server.name, nextjs_dev = aws_iam_role.nextjs_dev.name }", attach)

    def test_browserbase_is_for_the_two_dev_roles_and_the_maps_loop(self):
        self.assertNotIn('resource "aws_secretsmanager_secret_version" "browserbase"', TF)
        self.assertNotRegex(TF, r"bb_live_[A-Za-z0-9]{6,}")
        policy = block("aws_secretsmanager_secret_policy", "browserbase")
        self.assertIn('Effect    = "Deny"', policy)
        # spend-crawl reads this secret alone, so it is named on this policy, not in browserbase_readers (which the
        # search and fetch keys share).
        self.assertIn('"aws:PrincipalArn" = concat(local.games_mp_admin_principals, local.browserbase_readers, [aws_iam_role.spend_crawl.arn])', policy)
        self.assertIn("browserbase_readers = [aws_iam_role.dev_server.arn, aws_iam_role.nextjs_dev.arn, aws_iam_role.dolphin_maps_loop.arn, aws_iam_role.search_fetch_usage.arn]", TF)
        # dev-ebs-only is the I/O box's role too (io-box.tf): never a reader.
        self.assertNotIn("dev_ebs_only", TF[TF.index("browserbase_readers"):TF.index("browserbase_readers") + 300])
        doc = block("aws_iam_policy_document", "browserbase_read")
        self.assertIn('actions   = ["secretsmanager:GetSecretValue"]', doc)
        self.assertIn("resources = [aws_secretsmanager_secret.browserbase.arn]", doc)
        attach = block("aws_iam_role_policy_attachment", "browserbase_read")
        self.assertIn("{ dev_server = aws_iam_role.dev_server.name, nextjs_dev = aws_iam_role.nextjs_dev.name }", attach)

    def test_search_fetch_api_keys_are_for_the_two_dev_roles_and_the_scraping_jobs(self):
        self.assertNotIn('resource "aws_secretsmanager_secret_version" "search_fetch_api_key"', TF)
        self.assertNotRegex(TF, r"sk-[0-9a-f]{24,}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|\b[0-9a-f]{24}\b")
        for key in ("deepseek", "exa", "scrapingdog"):
            self.assertRegex(TF, rf"\n    {key} +=")
        policy = block("aws_secretsmanager_secret_policy", "search_fetch_api_key")
        self.assertIn('Effect    = "Deny"', policy)
        # spend-crawl reads the DeepSeek and ScrapingDog keys (their balance and credits), named per key, never Exa's.
        self.assertIn('"aws:PrincipalArn" = concat(local.games_mp_admin_principals, local.search_fetch_api_key_readers,\n'
                      '      contains(local.spend_crawl_search_keys, each.key) ? [aws_iam_role.spend_crawl.arn] : [])', policy)
        self.assertIn("search_fetch_api_key_readers = local.browserbase_readers", TF)
        doc = block("aws_iam_policy_document", "search_fetch_api_keys_read")
        self.assertIn("resources = [for s in aws_secretsmanager_secret.search_fetch_api_key : s.arn]", doc)
        self.assertIn("{ dev_server = aws_iam_role.dev_server.name, nextjs_dev = aws_iam_role.nextjs_dev.name }",
                      block("aws_iam_role_policy_attachment", "search_fetch_api_keys_read"))
        for f in ("dolphin-maps-loop.tf",):
            src = (ROOT / f).read_text()
            # The job reads Browserbase and the search-fetch keys together (its own other secrets may sit between).
            self.assertRegex(src, r"aws_secretsmanager_secret\.browserbase\.arn(, aws_secretsmanager_secret\.\w+\.arn)*\], "
                                  r"\[for s in aws_secretsmanager_secret\.search_fetch_api_key : s\.arn\]\)")
            for key, env in (("deepseek", "DEEPSEEK"), ("exa", "EXA"), ("scrapingdog", "SCRAPINGDOG")):
                self.assertRegex(src, rf'{env}_SECRET_ID += aws_secretsmanager_secret.search_fetch_api_key\["{key}"\].name')

    def test_claw_master_backup_key_is_for_the_metal_role_only(self):
        self.assertNotIn('resource "aws_secretsmanager_secret_version" "claw_master_backup_key"', TF)
        self.assertNotRegex(TF, r"sk-ant-[A-Za-z0-9_-]{6,}")
        policy = block("aws_secretsmanager_secret_policy", "claw_master_backup_key")
        self.assertIn('Effect    = "Deny"', policy)
        self.assertIn('concat(local.games_mp_admin_principals, local.claw_master_backup_key_readers)', policy)
        self.assertIn(
            "claw_master_backup_key_readers = concat([aws_iam_role.dev_server.arn, aws_iam_role.nextjs_dev.arn], aws_iam_role.claw_master_server[*].arn)", TF)
        doc = block("aws_iam_policy_document", "claw_master_backup_key_read")
        self.assertIn("resources = [aws_secretsmanager_secret.claw_master_backup_key.arn]", doc)
        attach = block("aws_iam_role_policy_attachment", "claw_master_backup_key_read")
        self.assertIn("aws_iam_role.dev_server.name", attach)
        self.assertNotIn("nextjs_dev", attach)

    def test_pricing_is_public_price_lists_only(self):
        doc = block("aws_iam_policy_document", "dev_pricing_read")
        actions = set(re.findall(r'"(pricing:[A-Za-z]+)"', doc))
        self.assertEqual(actions, {"pricing:DescribeServices", "pricing:GetAttributeValues", "pricing:GetProducts",
                                   "pricing:ListPriceLists", "pricing:GetPriceListFileUrl"})
        self.assertNotRegex(TF, r'"(ce|cur|billing|budgets|aws-portal|account):', "no account spend or billing")

    def test_the_only_bedrock_here_is_deepseek_for_nextjs(self):
        # Owner, 2026-10-21: DeepSeek on the nextjs box too, as fcvm has it (opencode). That one policy is the only
        # Bedrock grant in this file, and it names DeepSeek's two models and nothing else.
        policy = TF.split('resource "aws_iam_policy" "nextjs_dev_bedrock_deepseek"', 1)[1].split("\n}\n", 1)[0]
        rest = TF.replace(policy, "")
        self.assertNotIn("bedrock:", rest)
        self.assertNotRegex(policy, r"foundation-model/(?!deepseek\.(v3\.2|r1-v1:0)\")")
        self.assertNotIn("anthropic", policy)



class FamilyTelegramBotTests(unittest.TestCase):
    """Family's bot token is the owner's: its own policy admits administration, the metal boxes (read) and the owner's
    container session (read and put); every member's ct-<member> session is refused, old sessions included."""

    def policy(self):
        doc = TF[TF.index('resource "aws_secretsmanager_secret_policy" "family_telegram_bot"'):]
        return doc[:doc.index("\n}\n")]

    def test_the_owner_session_reads_and_sets_and_nobody_else_sets(self):
        doc = self.policy()
        self.assertIn('Condition = { StringEquals = { "aws:userid" = local.family_apple_owner_session } }', doc)
        self.assertIn('"secretsmanager:PutSecretValue", "secretsmanager:UpdateSecret"', doc)
        self.assertEqual(doc.count("local.nextjs_ct_serving ? { StringNotEquals"), 2, "both denies exempt only the owner session")

    def test_no_identity_policy_grants_it_to_the_whole_nextjs_role(self):
        self.assertNotIn("family_telegram_bot_put", TF)
        self.assertNotIn("family_telegram_bot", (ROOT / "nextjs-dev-fcvm-parity.tf").read_text())


class LightsTrackingKeyTests(unittest.TestCase):
    """Lights' 17TRACK key is the owner's, in the Telegram bot's shape: administration, the metal boxes (read) and the
    owner's container session (read and put); every member's ct-<member> session is refused."""

    def policy(self):
        doc = TF[TF.index('resource "aws_secretsmanager_secret_policy" "lights_tracking_api_key"'):]
        return doc[:doc.index("\n}\n")]

    def test_the_owner_session_reads_and_sets_and_nobody_else_sets(self):
        doc = self.policy()
        self.assertIn('Condition = { StringEquals = { "aws:userid" = local.family_apple_owner_session } }', doc)
        self.assertIn('"secretsmanager:PutSecretValue", "secretsmanager:UpdateSecret"', doc)
        self.assertEqual(doc.count("local.nextjs_ct_serving ? { StringNotEquals"), 2, "both denies exempt only the owner session")

    def test_no_value_and_no_whole_role_put(self):
        self.assertNotIn('resource "aws_secretsmanager_secret_version" "lights_tracking_api_key"', TF)
        self.assertNotIn("lights_tracking_api_key", (ROOT / "nextjs-dev-fcvm-parity.tf").read_text())


class StabilitySecretTests(unittest.TestCase):
    def test_value_is_out_of_band_and_not_in_deployed_apps(self):
        self.assertNotIn('resource "aws_secretsmanager_secret_version" "stability_api_key"', TF)
        self.assertNotIn('data "aws_secretsmanager_secret_version" "stability_api_key"', TF)
        self.assertNotIn('resource "vercel_project_environment_variable" "stability_api_key"', TF)
        self.assertNotRegex(TF, r"sk-[A-Za-z0-9]{20,}")

    def test_resource_policy_matches_the_existing_development_boundary(self):
        policy = block("aws_secretsmanager_secret_policy", "stability_api_key")
        self.assertIn('Effect    = "Deny"', policy)
        self.assertIn('Action    = "secretsmanager:GetSecretValue"', policy)
        self.assertIn('"aws:PrincipalArn" = concat(local.games_mp_admin_principals, local.elevenlabs_readers)', policy)

    def test_identity_policy_reuses_the_existing_attachment_with_exact_secret_scope(self):
        policy = block("aws_iam_policy_document", "elevenlabs_read")
        self.assertIn('actions   = ["secretsmanager:GetSecretValue"]', policy)
        self.assertIn('resources = [aws_secretsmanager_secret.stability_api_key.arn]', policy)
        attach = block("aws_iam_role_policy_attachment", "elevenlabs_read")
        self.assertIn('{ dev_server = aws_iam_role.dev_server.name, nextjs_dev = aws_iam_role.nextjs_dev.name }', attach)
        self.assertIn('policy_arn = aws_iam_policy.elevenlabs_read.arn', attach)
        self.assertNotIn('resource "aws_iam_policy" "stability_read"', TF)
        self.assertNotIn('resource "aws_iam_role_policy_attachment" "stability_read"', TF)

class MeshySecretTests(unittest.TestCase):
    """games/meshy-api-key (owner, 2026-11-28): Stability's boundary exactly."""

    def test_value_is_out_of_band_and_not_in_deployed_apps(self):
        for kind in ("resource", "data"):
            self.assertNotIn(f'{kind} "aws_secretsmanager_secret_version" "meshy_api_key"', TF)
        self.assertNotIn('resource "vercel_project_environment_variable" "meshy_api_key"', TF)
        self.assertNotRegex(TF, r"msy_[A-Za-z0-9]{20,}")
        secret = block("aws_secretsmanager_secret", "meshy_api_key")
        self.assertIn('name                    = "games/meshy-api-key"', secret)

    def test_only_administration_and_the_two_dev_roles_read_it_through_the_existing_attachment(self):
        policy = block("aws_secretsmanager_secret_policy", "meshy_api_key")
        self.assertIn('Effect    = "Deny"', policy)
        self.assertIn('Action    = "secretsmanager:GetSecretValue"', policy)
        self.assertIn('Resource  = aws_secretsmanager_secret.meshy_api_key.arn', policy)
        self.assertIn('"aws:PrincipalArn" = concat(local.games_mp_admin_principals, local.elevenlabs_readers)', policy)
        doc = block("aws_iam_policy_document", "elevenlabs_read")
        statement = re.search(r'statement \{\n    sid       = "ReadTheMeshyKey".*?\n  \}', doc, re.S).group()
        self.assertIn('actions   = ["secretsmanager:GetSecretValue"]', statement)
        self.assertIn('resources = [aws_secretsmanager_secret.meshy_api_key.arn]', statement)
        self.assertNotIn('resource "aws_iam_policy" "meshy_read"', TF)
        self.assertNotIn('resource "aws_iam_role_policy_attachment" "meshy_read"', TF)


class SunoSecretTests(unittest.TestCase):
    def test_session_stays_out_of_state_and_reuses_the_exact_creative_boundary(self):
        for kind in ("resource", "data"):
            self.assertNotIn(f'{kind} "aws_secretsmanager_secret_version" "suno_cookie"', TF)
        self.assertNotIn('resource "vercel_project_environment_variable" "suno_cookie"', TF)
        secret = block("aws_secretsmanager_secret", "suno_cookie")
        self.assertIn('name                    = "games/suno-cookie"', secret)
        policy = block("aws_secretsmanager_secret_policy", "suno_cookie")
        self.assertIn('Effect    = "Deny"', policy)
        self.assertIn('Action    = "secretsmanager:GetSecretValue"', policy)
        self.assertIn('Resource  = aws_secretsmanager_secret.suno_cookie.arn', policy)
        self.assertIn('"aws:PrincipalArn" = concat(local.games_mp_admin_principals, local.elevenlabs_readers)', policy)
        doc = block("aws_iam_policy_document", "elevenlabs_read")
        statement = re.search(r'statement \{\n    sid       = "ReadTheSunoSessionCookie".*?\n  \}', doc, re.S).group()
        self.assertIn('actions   = ["secretsmanager:GetSecretValue"]', statement)
        self.assertIn('resources = [aws_secretsmanager_secret.suno_cookie.arn]', statement)
        self.assertNotIn('resource "aws_iam_policy" "suno_read"', TF)
        self.assertNotIn('resource "aws_iam_role_policy_attachment" "suno_read"', TF)


class JevSecretTests(unittest.TestCase):
    """jev/api-key (owner, 2027-01-02): admin and both dev roles via existing dev-elevenlabs-read attachment."""

    def test_value_is_out_of_band_and_not_in_deployed_apps(self):
        for kind in ("resource", "data"):
            self.assertNotIn(f'{kind} "aws_secretsmanager_secret_version" "jev_api_key"', TF)
        self.assertNotIn('resource "vercel_project_environment_variable" "jev_api_key"', TF)
        self.assertNotRegex(TF, r"sk-jev-[A-Za-z0-9_-]{20,}")
        secret = block("aws_secretsmanager_secret", "jev_api_key")
        self.assertIn('name                    = "jev/api-key"', secret)

    def test_only_administration_and_the_two_dev_roles_read_it_through_the_existing_attachment(self):
        policy = block("aws_secretsmanager_secret_policy", "jev_api_key")
        self.assertIn('Effect    = "Deny"', policy)
        self.assertIn('Action    = "secretsmanager:GetSecretValue"', policy)
        self.assertIn('Resource  = aws_secretsmanager_secret.jev_api_key.arn', policy)
        self.assertIn('"aws:PrincipalArn" = concat(local.games_mp_admin_principals, local.elevenlabs_readers)', policy)
        doc = block("aws_iam_policy_document", "elevenlabs_read")
        statement = re.search(r'statement \{\n    sid       = "ReadTheJevKey".*?\n  \}', doc, re.S).group()
        self.assertIn('actions   = ["secretsmanager:GetSecretValue"]', statement)
        self.assertIn('resources = [aws_secretsmanager_secret.jev_api_key.arn]', statement)
        self.assertNotIn('resource "aws_iam_policy" "jev_read"', TF)
        self.assertNotIn('resource "aws_iam_role_policy_attachment" "jev_read"', TF)


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
