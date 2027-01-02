#!/usr/bin/env python3
"""lights-accounts-stage*.tf: Lights' accounts on staging. Off until switched on step by step; all of the hostname behind Access before it is
routed, but the two federation documents AWS reads and, later, the app's thirteen addresses, each alone; a token for the site that opens three
addresses; the site's own signing key, made once and behind no switch; the DNS of a sending domain that dolphin-aws makes; and nothing of Family's or Costume Party's."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def code(text):
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


HOST, MAIL = (code((ROOT / f"lights-accounts-stage{part}.tf").read_text()) for part in ("", "-mail"))
STAGE = code((ROOT / "workers-stage.tf").read_text())
EVERYTHING = "\n".join(code(path.read_text()) for path in sorted(ROOT.glob("*.tf")))
ACCESS = "cloudflare_zero_trust_access_application"
POLICY = "cloudflare_zero_trust_access_policy"
CHECK = "cloudflare_zero_trust_access_service_token.lights_accounts_stage_check[each.key]"
SITE = "cloudflare_zero_trust_access_service_token.lights_accounts_stage_site"
APP = ["signin-nonce", "signin-provider", "signin-code-ask", "signin-code-use", "signup", "refresh", "signout", "me", "tokens",
       "stepup", "session-list", "session-end-one", "session-end-others"]
PAGE = ["auth/authorize", "auth/mail", "auth/code", "auth/signup", "auth/token", ".well-known/jwks.json"]
MCP = code((ROOT / "lights-mcp-stage.tf").read_text())
AGENTS_KEY = "tls_private_key.lights_accounts_stage_agents"


def block(text, header):
    m = re.search(r"^%s \{\n(.*?)^\}" % re.escape(header), text, re.M | re.S)
    assert m, header
    return m.group(1)


def resource(text, kind, name):
    return block(text, f'resource "{kind}" "{name}"')


def policies(app):
    return re.findall(r'id\s*=\s*cloudflare_zero_trust_access_policy\.(\w+)(?:\[(?:each\.key|"stage")\])?\.id,?\s+precedence\s*=\s*(\d+)', app)


# the site's own key, and what our agents read the shown address from
UNSWITCHED = ['resource "random_bytes" "lights_accounts_stage_site_key"', 'resource "aws_secretsmanager_secret" "lights_accounts_stage_review"',
              'resource "aws_secretsmanager_secret_policy" "lights_accounts_stage_review"', 'resource "tls_private_key" "lights_accounts_stage_agents"']
HOSTS_OWN = policies(resource(STAGE, ACCESS, "workers_stage")) + [("lights_accounts_stage_check", "4")]


class SwitchTests(unittest.TestCase):
    def test_all_but_the_page_are_on_and_each_needs_what_comes_before_it(self):
        names = re.findall(r'^variable "(\w+)"', HOST, re.M)
        page = block(HOST, f'variable "{names.pop()}"')
        self.assertIn("  default     = false\n", page)
        self.assertIn("condition     = !var.lights_accounts_stage_page_enabled || var.lights_accounts_stage_routes_enabled\n", page)
        self.assertEqual(names, [f"lights_accounts_stage_{step}_enabled" for step in ("address", "mail_dns", "routes")])
        for name in names:
            self.assertIn("  default     = true\n", block(HOST, f'variable "{name}"'))
            if name != names[0]:
                self.assertIn(f"condition     = !var.{name} || var.{names[0]}\n", block(HOST, f'variable "{name}"'))

    def test_nothing_is_made_while_they_are_off(self):
        self.assertIn('lights_accounts_stage_address = toset(var.lights_accounts_stage_address_enabled ? ["stage"] : [])', HOST)
        self.assertIn('lights_accounts_stage_routes  = toset(var.lights_accounts_stage_routes_enabled ? ["stage"] : [])', HOST)
        self.assertIn('lights_accounts_stage_mail_dns = toset(var.lights_accounts_stage_mail_dns_enabled ? ["stage"] : [])', MAIL)
        self.assertRegex(HOST, r"lights_accounts_stage_site_secrets = var\.lights_accounts_stage_routes_enabled \? \{[^}]*\} : \{\}\n")
        for text, on in ((HOST, ["for_each = local.lights_accounts_stage_address", "for_each = local.lights_accounts_stage_routes",
                                 "for_each = toset(var.lights_accounts_stage_routes_enabled ? local.lights_accounts_stage_app_paths : [])",
                                 'for_each = toset(var.lights_accounts_stage_page_enabled ? ["stage"] : [])',
                                 "for_each = toset(var.lights_accounts_stage_page_enabled ? local.lights_accounts_stage_page_paths : [])"]),
                         (MAIL, ["for_each = local.lights_accounts_stage_mail_dns", "count = var.lights_accounts_stage_mail_dns_enabled ? 3 : 0"])):
            made = re.findall(r'^((?:resource|module|import|data)\b[^\n]*) \{\n([^\n]*)', text, re.M)
            self.assertTrue(made)
            for header, first in made:
                if header not in UNSWITCHED:
                    self.assertIn(re.sub(r"\s+", " ", first).strip(), on, header)
        for header in UNSWITCHED:
            self.assertNotRegex(block(HOST, header), r"(?m)^  (for_each|count)\b")


class AddressTests(unittest.TestCase):
    def test_the_first_switch_opens_the_two_federation_documents_alone(self):
        self.assertIn('lights_accounts_stage_hostname = "lights-accounts-stage.dolphin-labs.dev"', HOST)
        paths = re.search(r"lights_accounts_stage_public_paths = \[(.*?)\]", HOST, re.S).group(1)
        self.assertEqual(re.findall(r'"([^"]*)"', paths),
                         ["aws-federation/.well-known/jwks.json", "aws-federation/.well-known/openid-configuration"])
        app = resource(HOST, ACCESS, "lights_accounts_stage_federation")
        self.assertIn('domain     = "${local.lights_accounts_stage_hostname}/${local.lights_accounts_stage_public_paths[0]}"', app)
        # the whole of it, so that nothing can stand beside the two
        self.assertIn("""  destinations = [
    for path in local.lights_accounts_stage_public_paths : { type = "public", uri = "${local.lights_accounts_stage_hostname}/${path}" }
  ]
""", app)
        self.assertEqual(policies(app), [("lights_accounts_stage_federation", "1")])
        self.assertIn("depends_on = [cloudflare_workers_custom_domain.lights_accounts_stage]", app)
        self.assertEqual(EVERYTHING.count(POLICY + ".lights_accounts_stage_federation["), 1)

    def test_the_whole_host_is_protected_and_before_it_is_routed(self):
        host = resource(HOST, ACCESS, "lights_accounts_stage_host")
        self.assertIn("domain           = local.lights_accounts_stage_hostname", host)
        self.assertIn('{ type = "public", uri = local.lights_accounts_stage_hostname }', host)
        self.assertIn("prevent_destroy = true", host)
        self.assertEqual(len(HOSTS_OWN), 4)
        self.assertEqual(policies(host), HOSTS_OWN)
        domain = resource(HOST, "cloudflare_workers_custom_domain", "lights_accounts_stage")
        self.assertIn("service    = local.lights_accounts_stage_worker", domain)
        self.assertIn("prevent_destroy = true", domain)
        before = domain.split("depends_on = [", 1)[1].split("]", 1)[0]
        self.assertEqual(re.findall(r"\S+(?=,)", before),
                         [ACCESS + ".lights_accounts_stage_host", "cloudflare_workers_script_subdomain.lights_accounts_stage"])

    def test_the_worker_gets_no_other_address_and_no_other_application_names_the_host(self):
        off = resource(HOST, "cloudflare_workers_script_subdomain", "lights_accounts_stage")
        self.assertRegex(off, r"\benabled\s*= false")
        self.assertRegex(off, r"previews_enabled\s*= false")
        # the import, the switches and the custom domain
        self.assertEqual(EVERYTHING.count("local.lights_accounts_stage_worker"), 3)
        apps = re.findall(r'^resource "%s" "(\w+)" \{\n(.*?)^\}' % ACCESS, EVERYTHING, re.M | re.S)
        naming = [name for name, body in apps if "lights_accounts_stage_hostname" in body or "lights-accounts-stage" in body]
        self.assertEqual(sorted(naming), [f"lights_accounts_stage_{name}" for name in ("app", "beneath", "federation", "host", "page", "site")])

    def test_the_check_token_opens_this_hostname_alone_and_only_the_deploys_have_it(self):
        self.assertEqual(re.findall(r"token_id = (\S+)", resource(HOST, POLICY, "lights_accounts_stage_check")), [CHECK + ".id"])
        # the host, and the two applications that take a part of it
        self.assertEqual(EVERYTHING.count(POLICY + ".lights_accounts_stage_check["), 3)
        for name, secret, half in (("id", "LIGHTS_ACCOUNTS_STAGE_ACCESS_CLIENT_ID", "client_id"),
                                   ("secret", "LIGHTS_ACCOUNTS_STAGE_ACCESS_CLIENT_SECRET", "client_secret")):
            sec = resource(HOST, "github_actions_environment_secret", f"lights_accounts_stage_check_{name}")
            self.assertIn(f'secret_name     = "{secret}"', sec)
            self.assertIn("github_repository_environment.dolphin_labs_cloudflare_deploy.environment", sec)
            self.assertIn("depends_on      = [github_repository_environment_deployment_policy.dolphin_labs_cloudflare_deploy_main]", sec)
            self.assertRegex(sec, r"(?m)^  plaintext_value\s*= %s$" % re.escape(f"{CHECK}.{half}"))
            self.assertEqual(EVERYTHING.count(f"{CHECK}.{half}"), 1)
        # what turns dolphin-labs' deploy on comes last
        url = resource(HOST, "github_actions_environment_variable", "lights_accounts_stage_url")
        self.assertIn('variable_name = "LIGHTS_ACCOUNTS_STAGE_URL"', url)
        for before in (ACCESS + ".lights_accounts_stage_federation", "github_actions_environment_secret.lights_accounts_stage_check_id",
                       "github_actions_environment_secret.lights_accounts_stage_check_secret"):
            self.assertIn(before, url.split("depends_on = [", 1)[1])


class RouteTests(unittest.TestCase):
    def test_the_apps_thirteen_addresses_are_open_each_by_itself(self):
        # dolphin-labs services/identity/scripts/deploy-check.mjs, `lights`, `opens`: changed in the same review
        listed = re.search(r"lights_accounts_stage_app_paths = \[for name in \[(.*?)\] : \"v1/app/\$\{name\}\"\]", HOST, re.S).group(1)
        self.assertEqual(re.findall(r'"([^"]*)"', listed), APP)
        self.assertEqual(len(APP), 13)
        app = resource(HOST, ACCESS, "lights_accounts_stage_app")
        self.assertIn('domain     = "${local.lights_accounts_stage_hostname}/${each.value}"', app)
        self.assertEqual(re.findall(r"uri = (\S+)", app), ['"${local.lights_accounts_stage_hostname}/${each.value}"'])
        self.assertEqual(policies(app), [("lights_accounts_stage_app", "1")])
        self.assertEqual(EVERYTHING.count(POLICY + ".lights_accounts_stage_app["), 1)
        # the federation's, this one and the page's, and no fourth way past the sign-in
        self.assertEqual(re.findall(r'decision\s*= "(\w+)"', HOST), ["non_identity", "bypass", "bypass", "bypass", "non_identity"])

    def test_the_pages_six_addresses_are_open_each_by_itself_and_never_all_of_auth(self):
        # dolphin-labs services/identity/scripts/deploy-check.mjs, `LIGHTS_PAGE`: changed in the same review
        listed = re.search(r"lights_accounts_stage_page_paths = \[(.*?)\]", HOST).group(1)
        self.assertEqual(re.findall(r'"([^"]*)"', listed), PAGE)
        app = resource(HOST, ACCESS, "lights_accounts_stage_page")
        self.assertIn('domain     = "${local.lights_accounts_stage_hostname}/${each.value}"', app)
        self.assertEqual(re.findall(r"uri = (\S+)", app), ['"${local.lights_accounts_stage_hostname}/${each.value}"'])
        self.assertEqual(policies(app), [("lights_accounts_stage_page", "1")])
        self.assertEqual(EVERYTHING.count(POLICY + ".lights_accounts_stage_page["), 1)
        self.assertNotIn("auth/*", HOST)

    def test_what_is_beneath_one_stays_behind_the_hosts_own_policies_and_is_closed_first(self):
        beneath = resource(HOST, ACCESS, "lights_accounts_stage_beneath")
        self.assertIn("""  destinations = [
    for path in concat(local.lights_accounts_stage_app_paths, local.lights_accounts_stage_site_paths, local.lights_accounts_stage_page_paths) : { type = "public", uri = "${local.lights_accounts_stage_hostname}/${path}/*" }
  ]
""", beneath)
        self.assertEqual(policies(beneath), HOSTS_OWN)
        for opened in ("app", "site", "page"):
            before = resource(HOST, ACCESS, f"lights_accounts_stage_{opened}").split("depends_on = [", 1)[1]
            for first in ("cloudflare_workers_custom_domain.lights_accounts_stage,", ACCESS + ".lights_accounts_stage_beneath,"):
                self.assertIn(first, before)

    def test_the_sites_token_opens_its_three_addresses_and_only_the_site_has_it(self):
        self.assertIn('lights_accounts_stage_site_paths = ["v1/identity/held", "v1/identity/stands", "v1/keys"]', HOST)
        app = resource(HOST, ACCESS, "lights_accounts_stage_site")
        self.assertIn("""  destinations = [
    for path in local.lights_accounts_stage_site_paths : { type = "public", uri = "${local.lights_accounts_stage_hostname}/${path}" }
  ]
""", app)
        self.assertEqual(policies(app), HOSTS_OWN + [("lights_accounts_stage_site", "5")])
        self.assertEqual(EVERYTHING.count(POLICY + ".lights_accounts_stage_site["), 1)
        self.assertEqual(re.findall(r"token_id = (\S+)", resource(HOST, POLICY, "lights_accounts_stage_site")), [SITE + "[each.key].id"])
        for name, half in (("LIGHTS_ACCOUNTS_ACCESS_ID", "client_id"), ("LIGHTS_ACCOUNTS_ACCESS_SECRET", "client_secret")):
            self.assertRegex(HOST, r'%s\s+= %s\n' % (name, re.escape(f'{SITE}["stage"].{half}')))
            self.assertEqual(EVERYTHING.count(f'{SITE}["stage"].{half}'), 1)
        self.assertEqual(EVERYTHING.count("local.lights_accounts_stage_site_secrets"), 1)
        version = resource(code((ROOT / "lights-vision.tf").read_text()), "aws_secretsmanager_secret_version", "lights_vision_worker")
        self.assertIn("local.lights_accounts_stage_site_secrets", version)


class SiteKeyTests(unittest.TestCase):
    def test_it_is_made_once_and_goes_only_into_the_sites_container_behind_no_switch(self):
        key = resource(HOST, "random_bytes", "lights_accounts_stage_site_key")
        self.assertRegex(key, r"(?m)^  length = 32$")
        self.assertIn("prevent_destroy = true", key)
        self.assertEqual(EVERYTHING.count("random_bytes.lights_accounts_stage_site_key"), 1)
        # as the site and its loader take it: at most 32 characters of a name, a colon, the seed in hex
        named = re.search(r"lights_accounts_stage_site_key = \{\n    DOLPHIN_ACCOUNTS_KEY = \"([a-z0-9-]+):\$\{random_bytes\.lights_accounts_stage_site_key\.hex\}\"\n  \}\n", HOST)
        self.assertRegex(named.group(1), r"\Alights-stage-site-\d{4}-\d{2}-\d{2}\Z")
        self.assertLessEqual(len(named.group(1)), 32)
        self.assertEqual(EVERYTHING.count("local.lights_accounts_stage_site_key"), 1)
        version = resource(code((ROOT / "lights-vision.tf").read_text()), "aws_secretsmanager_secret_version", "lights_vision_worker")
        self.assertIn("local.lights_accounts_stage_site_key,", version)
        self.assertEqual(re.findall(r'output "([^"]*lights_accounts[^"]*)"', EVERYTHING), ["lights_accounts_stage_agents_public_key"])


class AgentsKeyTests(unittest.TestCase):
    def test_it_is_made_once_and_goes_only_to_the_agent_server_and_only_its_public_half_is_shown(self):
        key = resource(HOST, "tls_private_key", "lights_accounts_stage_agents")
        self.assertIn('algorithm   = "ECDSA"', key)
        self.assertIn('ecdsa_curve = "P256"', key)
        self.assertIn("prevent_destroy = true", key)
        self.assertEqual(sorted(re.findall(re.escape(AGENTS_KEY) + r"\.(\w+)", EVERYTHING)), ["private_key_pem_pkcs8", "public_key_pem"])
        self.assertIn(f"{AGENTS_KEY}.public_key_pem", block(HOST, 'output "lights_accounts_stage_agents_public_key"'))
        self.assertEqual(EVERYTHING.count("local.lights_accounts_stage_agents_secrets"), 1)

    def test_the_agent_server_gets_it_behind_the_last_switch_which_is_off_and_needs_the_page(self):
        self.assertRegex(MCP, r"(?m)^  lights_mcp_stage_accounts = false$")
        version = resource(MCP, "aws_secretsmanager_secret_version", "lights_mcp_stage")
        self.assertIn("jsonencode(merge(local.lights_mcp_stage_accounts ? local.lights_accounts_stage_agents_secrets : {}, {", version)
        self.assertIn("condition     = !local.lights_mcp_stage_accounts || var.lights_accounts_stage_page_enabled", MCP)


class ShownAddressTests(unittest.TestCase):
    def test_our_agents_read_the_shown_address_with_exactly_the_readers_of_their_token(self):
        self.assertIn('name        = "workers-stage-agents/lights-accounts-review"', resource(HOST, "aws_secretsmanager_secret", "lights_accounts_stage_review"))
        policy = " ".join(resource(HOST, "aws_secretsmanager_secret_policy", "lights_accounts_stage_review").split())
        token, here = "aws_secretsmanager_secret.stage_workers_agent_access.arn", "aws_secretsmanager_secret.lights_accounts_stage_review.arn"
        self.assertTrue(policy.endswith(f"policy = replace(aws_secretsmanager_secret_policy.stage_workers_agent_access.policy, {token}, {here})"))
        # its value is the script's alone: none in Terraform's state
        self.assertNotIn("aws_secretsmanager_secret_version", HOST)


class OwnTests(unittest.TestCase):
    def test_nothing_of_familys_or_costumes_is_named(self):
        for text in (HOST, MAIL):
            self.assertNotRegex(text, r"(?i)family|costume")

    def test_the_mail_is_dns_alone_for_the_domain_that_dolphin_aws_makes(self):
        self.assertIn('domain = "lights-mail.dolphin-labs.dev"', MAIL)
        self.assertIn('bounce = "bounce.lights-mail.dolphin-labs.dev"', MAIL)
        self.assertEqual(sorted(re.findall(r'^(\w+) "(\w+)"', MAIL, re.M)), [("data", "aws_sesv2_email_identity")] + [("resource", "cloudflare_dns_record")] * 3)
        read = block(MAIL, 'data "aws_sesv2_email_identity" "lights_accounts_stage"')
        self.assertRegex(read, r"provider\s+= aws\.dolphin\n")
        self.assertRegex(read, r"email_identity\s+= local\.lights_accounts_stage_mail\.domain\n")
        dkim = resource(MAIL, "cloudflare_dns_record", "lights_accounts_stage_dkim")
        self.assertEqual(dkim.count('data.aws_sesv2_email_identity.lights_accounts_stage["stage"].dkim_signing_attributes[0].tokens[count.index]'), 2)
        for name, kind, content in (("mx", "MX", '"feedback-smtp.us-west-1.amazonses.com"'), ("spf", "TXT", r'"\"v=spf1 include:amazonses.com ~all\""')):
            record = resource(MAIL, "cloudflare_dns_record", f"lights_accounts_stage_mail_from_{name}")
            self.assertRegex(record, r'type\s+= "%s"' % kind)
            self.assertRegex(record, r"content\s+= %s" % re.escape(content))
            self.assertRegex(record, r"name\s+= local\.lights_accounts_stage_mail\.bounce")


if __name__ == "__main__":
    unittest.main(buffer=True)
