#!/usr/bin/env python3
"""family-mcp-stage.tf: Family's staging MCP Worker gets an OAuth KV namespace (its id a variable of dolphin-labs'
main-only cloudflare-deploy environment), an Access for SaaS application admitting the family allowlist only, and an
administration-only workers-stage/family-mcp container, all behind one switch that defaults to false; its hostname and
public bypass are behind a second switch, also false, that needs the first. No address or secret value is in a file."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "family-mcp-stage.tf").read_text()
CLOUDFLARE = (ROOT / "cloudflare.tf").read_text()
PEOPLE = (ROOT / "people.tf").read_text()
GAMES_MP = (ROOT / "games-multiplayer.tf").read_text()
LOADER = (ROOT / "scripts" / "workers-stage-secrets.sh").read_text()
README = (ROOT / "README.md").read_text()
AGENTS = (ROOT / "AGENTS.md").read_text()
EVERYTHING = "\n".join(path.read_text() for path in sorted(ROOT.glob("*.tf")))


def code(text):
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


def block(text, kind, name):
    m = re.search(r'^%s "%s" \{\n(.*?)^\}' % (re.escape(kind), re.escape(name)), code(text), re.M | re.S)
    assert m, (kind, name)
    return m.group(1)


def resources(text):
    return re.findall(r'^resource "(\w+)" "(\w+)" \{\n(.*?)^\}', code(text), re.M | re.S)


def section(text, heading):
    m = re.search(r"^(#+) %s\n(.*?)(?=^#{1,3} )" % re.escape(heading), text, re.M | re.S)
    assert m, heading
    return m.group(2)


def bullet(text, start):
    m = re.search(r"^- \*\*%s.*?(?=^- |^#|\Z)" % re.escape(start), text, re.M | re.S)
    assert m, start
    return m.group()


class GateTests(unittest.TestCase):
    def test_both_switches_default_to_false_and_the_route_needs_both(self):
        self.assertRegex(TF, r"(?m)^  family_mcp_stage_enabled = false$")
        self.assertRegex(TF, r"(?m)^  family_mcp_stage_routed  = false$")
        self.assertEqual(len(re.findall(r"(?m)^  family_mcp_stage_(enabled|routed)\s*=", TF)), 2)
        self.assertRegex(TF, r"(?m)^  family_mcp_stage_route\s+= local\.family_mcp_stage_enabled && local\.family_mcp_stage_routed$")
        # No other file may switch it on behind the file's back.
        self.assertEqual(EVERYTHING.count("family_mcp_stage_enabled ="), 1)
        self.assertEqual(EVERYTHING.count("family_mcp_stage_routed  ="), 1)

    def test_every_resource_is_behind_a_switch_and_only_the_routing_behind_the_second(self):
        found = {(kind, name): body for kind, name, body in resources(TF)}
        routed = {("cloudflare_workers_custom_domain", "family_mcp_stage"),
                  ("cloudflare_zero_trust_access_policy", "family_mcp_stage_public"),
                  ("cloudflare_zero_trust_access_application", "family_mcp_stage_public")}
        self.assertTrue(routed <= set(found))
        for key, body in found.items():
            gates = re.findall(r"(?m)^  count\s+= local\.(family_mcp_stage_enabled|family_mcp_stage_route) \? 1 : 0$", body)
            self.assertEqual(gates, ["family_mcp_stage_route" if key in routed else "family_mcp_stage_enabled"], key)
        self.assertNotRegex(code(TF), r'resource "cloudflare_workers_route"|resource "cloudflare_dns_record"')

    def test_routing_alone_is_refused_by_the_outputs_precondition(self):
        out = block(TF, "output", "family_mcp_stage")
        self.assertIn("condition     = local.family_mcp_stage_enabled || !local.family_mcp_stage_routed", out)

    def test_the_public_bypass_comes_after_the_hostname(self):
        for kind in ("cloudflare_zero_trust_access_policy", "cloudflare_zero_trust_access_application"):
            body = block(TF, 'resource "%s"' % kind, "family_mcp_stage_public")
            self.assertIn("depends_on = [cloudflare_workers_custom_domain.family_mcp_stage]", body)
        app = block(TF, 'resource "cloudflare_zero_trust_access_application"', "family_mcp_stage_public")
        self.assertIn("domain     = local.family_mcp_stage_hostname", app)
        self.assertRegex(TF, r'(?m)^  family_mcp_stage_hostname = "family-mcp-stage\.dolphin-labs\.dev"$')

    def test_the_kv_namespace_is_kept_and_its_id_goes_to_the_main_only_deploy_environment(self):
        kv = block(TF, 'resource "cloudflare_workers_kv_namespace"', "family_mcp_stage_oauth")
        self.assertIn('title      = "family-mcp-stage-oauth"', kv)
        self.assertIn("prevent_destroy = true", kv)
        var = block(TF, 'resource "github_actions_environment_variable"', "family_mcp_stage_kv")
        self.assertIn("provider      = github.dolphin_labs_ci", var)
        self.assertIn("repository    = local.dolphin_labs_ci_repository", var)
        self.assertIn("environment   = github_repository_environment.dolphin_labs_cloudflare_deploy.environment", var)
        self.assertIn('variable_name = "FAMILY_MCP_STAGE_KV_ID"', var)
        self.assertIn("value         = cloudflare_workers_kv_namespace.family_mcp_stage_oauth[0].id", var)
        self.assertEqual(EVERYTHING.count('"FAMILY_MCP_STAGE_KV_ID"'), 1)
        self.assertNotIn("github_actions_environment_secret", TF)


class AccessTests(unittest.TestCase):
    def test_the_oidc_application_admits_the_family_allowlist_and_nothing_else(self):
        app = block(TF, 'resource "cloudflare_zero_trust_access_application"', "family_mcp_stage_oidc")
        self.assertIn('type       = "saas"', app)
        self.assertIn('auth_type = "oidc"', app)
        self.assertIn('redirect_uris = ["https://${local.family_mcp_stage_hostname}/callback"]', app)
        self.assertIn('grant_types   = ["authorization_code_with_pkce"]', app)
        self.assertIn("app_launcher_visible = false", app)
        self.assertEqual(re.findall(r"id\s*=\s*(\S+)\s+precedence\s*=\s*(\d+)", app),
                         [("cloudflare_zero_trust_access_policy.cc_games_allowed.id", "1")])
        # cc_games_allowed is the family allowlist: the people.tf family list, read from people/addresses.
        allowed = block(CLOUDFLARE, 'resource "cloudflare_zero_trust_access_policy"', "cc_games_allowed")
        self.assertIn('decision         = "allow"', allowed)
        self.assertIn("for email in local.dev_allowed_emails : { email = { email = email } }", allowed)
        self.assertRegex(PEOPLE, r"(?m)^  dev_allowed_emails\s+= nonsensitive\(local\.people\.family\)")
        # No list of its own and no allow policy of its own.
        self.assertNotRegex(code(TF), r'decision\s*=\s*"allow"')
        self.assertNotRegex(code(TF), r"\bemail\s*=")

    def test_only_the_routed_host_is_bypassed(self):
        pol = block(TF, 'resource "cloudflare_zero_trust_access_policy"', "family_mcp_stage_public")
        self.assertIn('decision   = "bypass"', pol)
        self.assertEqual(len(re.findall(r'decision\s*=\s*"bypass"', code(TF))), 1)


class ContainerTests(unittest.TestCase):
    def test_the_container_is_administration_only(self):
        sec = block(TF, 'resource "aws_secretsmanager_secret"', "family_mcp_stage")
        self.assertIn("name                    = local.family_mcp_stage_secrets", sec)
        self.assertRegex(TF, r'(?m)^  family_mcp_stage_secrets\s+= "workers-stage/family-mcp"$')
        self.assertNotIn("provider", sec)  # this account, beside the other staging Workers' containers
        pol = block(TF, 'resource "aws_secretsmanager_secret_policy"', "family_mcp_stage")
        self.assertIn('Effect    = "Deny"', pol)
        self.assertIn('Principal = "*"', pol)
        self.assertIn('Action    = ["secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue"]', pol)
        self.assertIn('Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }', pol)
        self.assertIn("block_public_policy = true", pol)
        self.assertNotRegex(code(TF), r"dev_server|nextjs_dev|nextjs_ct")
        admins = re.search(r"games_mp_admin_principals = \[(.*?)\]", GAMES_MP, re.S).group(1)
        self.assertNotRegex(admins, r"dev_server|nextjs|parallel|member")

    def test_every_value_is_one_terraform_makes_and_matches_the_loader(self):
        ver = block(TF, 'resource "aws_secretsmanager_secret_version"', "family_mcp_stage")
        values = dict(re.findall(r"(?m)^    ([A-Z_]+)\s+= (.+)$", ver))
        self.assertEqual(set(values), {"ACCESS_CLIENT_ID", "ACCESS_CLIENT_SECRET", "ACCESS_AUTHORIZATION_URL",
                                       "ACCESS_TOKEN_URL", "ACCESS_JWKS_URL", "ACCESS_ISSUER", "ORBIT_API",
                                       "FAMILY_SERVICE_SECRET"})
        for name, value in values.items():
            # A reference, or a string built only from references: never a literal value.
            self.assertRegex(value, r'^(local|cloudflare_|random_password)\S*$|^"\$\{local\.family_mcp_oidc_base\}/\w+"$', name)
        self.assertEqual(values["FAMILY_SERVICE_SECRET"], "random_password.family_mcp_stage_service[0].result")
        self.assertEqual(values["ORBIT_API"], "local.family_stage_url")
        self.assertNotIn("FAMILY_SITE_URL", code(TF))  # a var in the Worker's wrangler.jsonc
        required = set(re.search(r'if sys.argv\[1\] == "family-mcp":.*?required = \{(.*?)\}', LOADER, re.S).group(1)
                       .replace('"', "").replace("\n", " ").replace(" ", "").split(","))
        self.assertEqual(required, set(values))

    def test_the_apis_copy_is_not_managed_here(self):
        self.assertNotRegex(code(TF), r"aws\.family|family-service|constellation/nonprod")


class NoValueTests(unittest.TestCase):
    MAILBOX = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+")

    def texts(self):
        return {
            "family-mcp-stage.tf": TF,
            "README.md (Family staging MCP)": section(README, "Family staging MCP"),
            "AGENTS.md (Family staging MCP)": bullet(AGENTS, "Family's remote MCP on staging"),
        }

    def test_no_email_address_in_a_file(self):
        for name, text in self.texts().items():
            self.assertIsNone(self.MAILBOX.search(text), name)

    def test_no_secret_value_or_account_id_in_a_file(self):
        for name, text in self.texts().items():
            self.assertNotRegex(text, r"cfat_|cfut_|AKIA[0-9A-Z]{16}|-----BEGIN", name)
            self.assertNotRegex(text, r"(?<![\w-])[0-9a-f]{32,}(?![\w-])", name)  # ids, tokens and hashes
            self.assertNotRegex(text, r"(?<![\w.-])\d{12}(?![\w-])", name)  # AWS account ids
        self.assertNotRegex(code(TF), r"(plaintext_value|secret_string)\s*=\s*\"")


if __name__ == "__main__":
    unittest.main(buffer=True)
