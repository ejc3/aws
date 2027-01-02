#!/usr/bin/env python3
"""costume-accounts-stage*.tf: Costume Party's accounts on staging. Off until switched on step by step; all of its hostname behind Access
before it is routed, but the two federation documents AWS reads and, later, the addresses that the app, its server and a mail's link call; keys, lock tables and mail of its own; and nothing of Family's."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def code(text):
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


HOST, KEYS, MAIL = (code((ROOT / f"costume-accounts-stage{part}.tf").read_text()) for part in ("", "-keys", "-mail"))
STAGE = code((ROOT / "workers-stage.tf").read_text())
EVERYTHING = "\n".join(code(path.read_text()) for path in sorted(ROOT.glob("*.tf")))
ACCESS = "cloudflare_zero_trust_access_application"
POLICY = "cloudflare_zero_trust_access_policy"
# the shown address's empty container, whose value comes from the key script
UNSWITCHED = ['resource "aws_secretsmanager_secret" "costume_accounts_stage_review"', 'resource "aws_secretsmanager_secret_policy" "costume_accounts_stage_review"']
TOKEN = 'cloudflare_zero_trust_access_service_token.costume_accounts_stage_check[each.key]'


OPEN = [".well-known/jwks.json", "auth/challenge", "auth/token", "auth/revoke",
        "v1/me", "v1/notices", "v1/sessions", "v1/sessions/end", "v1/sessions/end-others",
        "v1/signin/nonce", "v1/emails/code", "v1/stepup", "v1/waits", "v1/waits/stop",
        "v1/waits/leave", "v1/waits/leave/now", "v1/waits/leave/no", "v1/account/delete", "v1/account/delete/cancel",
        "auth/stop", "v1/stop", "auth/keep", "v1/server/ended", "v1/erasing/done"]


def block(text, header):
    m = re.search(r"^%s \{\n(.*?)^\}" % re.escape(header), text, re.M | re.S)
    assert m, header
    return m.group(1)


def resource(text, kind, name):
    return block(text, f'resource "{kind}" "{name}"')


def policies(app):
    return re.findall(r'id\s*=\s*cloudflare_zero_trust_access_policy\.(\w+)(?:\[(?:each\.key|"stage")\])?\.id,?\s+precedence\s*=\s*(\d+)', app)


class SwitchTests(unittest.TestCase):
    def test_all_four_are_on_three_each_needing_the_one_before_it_and_the_routes_the_address(self):
        names = re.findall(r'^variable "(\w+)"', HOST, re.M)
        self.assertEqual(names, [f"costume_accounts_stage_{step}_enabled" for step in ("address", "keys", "mail", "routes")])
        routes = block(HOST, f'variable "{names.pop()}"')
        self.assertIn("  default     = true\n", routes)
        self.assertIn(f"condition     = !var.costume_accounts_stage_routes_enabled || var.{names[0]}\n", routes)
        for before, name in zip([None, *names], names):
            self.assertIn("  default     = true\n", block(HOST, f'variable "{name}"'))
            if before:
                self.assertIn(f"condition     = !var.{name} || var.{before}\n", block(HOST, f'variable "{name}"'))

    def test_nothing_is_made_while_they_are_off(self):
        self.assertIn('costume_accounts_stage_address = toset(var.costume_accounts_stage_address_enabled ? ["stage"] : [])', HOST)
        self.assertIn('costume_accounts_stage_routes = toset(var.costume_accounts_stage_routes_enabled ? ["stage"] : [])', HOST)
        self.assertRegex(KEYS, r"costume_accounts_stage_keys = var\.costume_accounts_stage_keys_enabled \? \{")
        self.assertIn("costume_accounts_stage_mail_on = var.costume_accounts_stage_mail_enabled ? module.costume_key_broker_stage : {}", MAIL)
        for text, on in ((HOST, ["for_each = local.costume_accounts_stage_address", "for_each = local.costume_accounts_stage_routes",
                                  "for_each = toset(var.costume_accounts_stage_routes_enabled ? local.costume_accounts_stage_open_paths : [])"]),
                         (KEYS, ["for_each = local.costume_accounts_stage_keys", "for_each = module.costume_key_broker_stage"]),
                         (MAIL, ["for_each = local.costume_accounts_stage_mail_on", "count = var.costume_accounts_stage_mail_enabled ? 3 : 0"])):
            made = re.findall(r'^((?:resource|module|import|data)\b[^\n]*) \{\n([^\n]*)', text, re.M)
            self.assertTrue(made)
            for header, first in made:
                if header in UNSWITCHED:
                    continue
                self.assertIn(re.sub(r"\s+", " ", first).strip(), on, header)
        self.assertIn('table/costume-stage-key-locks" if var.costume_accounts_stage_keys_enabled', KEYS)


class ShownAddressTests(unittest.TestCase):
    def test_our_agents_read_the_shown_address_with_exactly_the_readers_of_their_token(self):
        self.assertIn('name        = "workers-stage-agents/costume-accounts-review"', resource(HOST, "aws_secretsmanager_secret", "costume_accounts_stage_review"))
        policy = " ".join(resource(HOST, "aws_secretsmanager_secret_policy", "costume_accounts_stage_review").split())
        token, here = "aws_secretsmanager_secret.stage_workers_agent_access.arn", "aws_secretsmanager_secret.costume_accounts_stage_review.arn"
        self.assertTrue(policy.endswith(f"policy = replace(aws_secretsmanager_secret_policy.stage_workers_agent_access.policy, {token}, {here})"))
        # its value is the script's alone: none in Terraform's state
        self.assertNotIn("aws_secretsmanager_secret_version", HOST)


class AddressTests(unittest.TestCase):
    def test_without_the_routes_only_the_two_federation_documents_skip_the_sign_in(self):
        self.assertIn('costume_accounts_stage_hostname = "costume-accounts-stage.dolphin-labs.dev"', HOST)
        paths = re.search(r"costume_accounts_stage_public_paths = \[(.*?)\]", HOST, re.S).group(1)
        self.assertEqual(re.findall(r'"([^"]*)"', paths),
                         ["aws-federation/.well-known/jwks.json", "aws-federation/.well-known/openid-configuration"])
        app = resource(HOST, ACCESS, "costume_accounts_stage_federation")
        self.assertIn('domain     = "${local.costume_accounts_stage_hostname}/${local.costume_accounts_stage_public_paths[0]}"', app)
        # the whole of it, so that nothing can stand beside the two
        self.assertIn("""  destinations = [
    for path in local.costume_accounts_stage_public_paths : { type = "public", uri = "${local.costume_accounts_stage_hostname}/${path}" }
  ]
""", app)
        self.assertEqual(policies(app), [("costume_accounts_stage_federation", "1")])
        self.assertIn("depends_on = [cloudflare_workers_custom_domain.costume_accounts_stage]", app)
        # the check's, this one and the open addresses', and no third way past the sign-in
        self.assertEqual(re.findall(r'decision\s*= "(\w+)"', HOST), ["non_identity", "bypass", "bypass"])
        self.assertEqual(EVERYTHING.count(POLICY + ".costume_accounts_stage_federation["), 1)

    def test_the_whole_host_is_protected_and_before_it_is_routed(self):
        host = resource(HOST, ACCESS, "costume_accounts_stage_host")
        self.assertIn("domain           = local.costume_accounts_stage_hostname", host)
        self.assertIn('{ type = "public", uri = local.costume_accounts_stage_hostname }', host)
        self.assertIn("prevent_destroy = true", host)
        stage = policies(resource(STAGE, ACCESS, "workers_stage"))
        self.assertTrue(stage)
        self.assertEqual(policies(host), stage + [("costume_accounts_stage_check", "4")])
        domain = resource(HOST, "cloudflare_workers_custom_domain", "costume_accounts_stage")
        self.assertIn("service    = local.costume_accounts_stage_worker", domain)
        self.assertIn("prevent_destroy = true", domain)
        before = domain.split("depends_on = [", 1)[1].split("]", 1)[0]
        self.assertEqual(re.findall(r"\S+(?=,)", before),
                         [ACCESS + ".costume_accounts_stage_host", "cloudflare_workers_script_subdomain.costume_accounts_stage"])

    def test_the_worker_gets_no_other_address_and_no_other_application_names_the_host(self):
        off = resource(HOST, "cloudflare_workers_script_subdomain", "costume_accounts_stage")
        self.assertRegex(off, r"\benabled\s*= false")
        self.assertRegex(off, r"previews_enabled\s*= false")
        # the import, the switches and the custom domain
        self.assertEqual(EVERYTHING.count("local.costume_accounts_stage_worker"), 3)
        apps = re.findall(r'^resource "%s" "(\w+)" \{\n(.*?)^\}' % ACCESS, EVERYTHING, re.M | re.S)
        naming = [name for name, body in apps if "costume_accounts_stage_hostname" in body or "costume-accounts-stage" in body]
        self.assertEqual(sorted(naming), [f"costume_accounts_stage_{name}" for name in ("beneath", "federation", "host", "open")])

    def test_the_check_token_opens_this_hostname_alone_and_only_the_deploys_have_it(self):
        self.assertEqual(re.findall(r"token_id = (\S+)", resource(HOST, POLICY, "costume_accounts_stage_check")), [TOKEN + ".id"])
        # the host, and what is beneath an open address
        self.assertEqual(EVERYTHING.count(POLICY + ".costume_accounts_stage_check["), 2)
        for name, secret, half in (("id", "COSTUME_ACCOUNTS_STAGE_ACCESS_CLIENT_ID", "client_id"),
                                   ("secret", "COSTUME_ACCOUNTS_STAGE_ACCESS_CLIENT_SECRET", "client_secret")):
            sec = resource(HOST, "github_actions_environment_secret", f"costume_accounts_stage_check_{name}")
            self.assertIn(f'secret_name     = "{secret}"', sec)
            self.assertIn("github_repository_environment.dolphin_labs_cloudflare_deploy.environment", sec)
            self.assertIn("depends_on      = [github_repository_environment_deployment_policy.dolphin_labs_cloudflare_deploy_main]", sec)
            self.assertRegex(sec, r"(?m)^  plaintext_value\s*= %s$" % re.escape(f"{TOKEN}.{half}"))
            self.assertEqual(EVERYTHING.count(f"{TOKEN}.{half}"), 1)


class RouteTests(unittest.TestCase):
    def test_each_address_is_open_by_itself_and_the_list_is_this_one(self):
        # dolphin-labs services/identity/scripts/deploy-check.mjs, `costume`, `opens`: changed in the same review
        listed = re.search(r"costume_accounts_stage_open_paths = \[\n(.*?)\n  \]", HOST, re.S).group(1)
        self.assertEqual(re.findall(r'"([^"]*)"', listed), OPEN)
        self.assertEqual(len(set(OPEN)), len(OPEN))
        app = resource(HOST, ACCESS, "costume_accounts_stage_open")
        self.assertIn('domain     = "${local.costume_accounts_stage_hostname}/${each.value}"', app)
        self.assertEqual(re.findall(r"uri = (\S+)", app), ['"${local.costume_accounts_stage_hostname}/${each.value}"'])
        self.assertEqual(policies(app), [("costume_accounts_stage_open", "1")])
        self.assertEqual(EVERYTHING.count(POLICY + ".costume_accounts_stage_open["), 1)

    def test_no_way_into_an_account_is_added_taken_off_or_got_back_there(self):
        for path in OPEN:
            self.assertNotRegex(path, r"identities|emails/(remove|verify)|codes|waits/(ask|act)|recovery|operator|groups|\*")

    def test_what_is_beneath_one_stays_behind_the_hosts_own_policies_and_is_closed_first(self):
        beneath = resource(HOST, ACCESS, "costume_accounts_stage_beneath")
        self.assertIn("""  destinations = [
    for path in local.costume_accounts_stage_open_paths : { type = "public", uri = "${local.costume_accounts_stage_hostname}/${path}/*" }
  ]
""", beneath)
        self.assertLessEqual(len(OPEN), 50)  # Cloudflare's "Domains per application"
        self.assertEqual(policies(beneath), policies(resource(HOST, ACCESS, "costume_accounts_stage_host")))
        before = resource(HOST, ACCESS, "costume_accounts_stage_open").split("depends_on = [", 1)[1]
        for first in ("cloudflare_workers_custom_domain.costume_accounts_stage,", ACCESS + ".costume_accounts_stage_beneath,"):
            self.assertIn(first, before)


class OwnTests(unittest.TestCase):
    def test_nothing_of_familys_is_named_but_the_code_of_the_modules(self):
        for text in (HOST, KEYS, MAIL):
            rest = re.sub(r'source\s+= "\./modules/family-(?:key-broker|key-locks|identity-mail)"', "", text)
            self.assertNotRegex(rest, r"(?i)family")

    def test_the_keys_and_the_locks_are_costumes_in_the_dolphin_account(self):
        # What the service signs with: dolphin-labs services/identity/wrangler.jsonc env.costume, changed in the same review.
        for line in ('issuer_url           = "https://${local.costume_accounts_stage_hostname}/aws-federation"', 'audience             = "sts.amazonaws.com"',
                     'subject              = "costume-accounts-stage:key-broker"'):
            self.assertIn(line, KEYS)
        broker, locks = block(KEYS, 'module "costume_key_broker_stage"'), block(KEYS, 'module "costume_key_locks_stage"')
        self.assertEqual(re.findall(r"^    (aws\S*)\s+= (\S+)", broker, re.M), [("aws", "aws"), ("aws.primary", "aws.dolphin"), ("aws.replica", "aws.dolphin")])
        self.assertEqual(re.findall(r"^    (aws\S*)\s+= (\S+)", locks, re.M), [("aws", "aws"), ("aws.first", "aws.dolphin"), ("aws.second", "aws.dolphin_us_west_2")])
        for call in (broker, locks):
            self.assertRegex(call, r'(?m)^  name\s+= "costume-stage"$')
            self.assertRegex(call, r"(?m)^  account_id\s+= local\.dolphin_account_id$")
        self.assertIn('{ first = "us-west-1", second = "us-west-2" }', KEYS)

    def test_the_mail_is_stopped_until_somebody_starts_it_and_goes_to_one_person_alone(self):
        self.assertIn('only_to = "simulator.amazonses.com"', MAIL)
        self.assertEqual(re.findall(r"[\w.+-]+@(?!\$)[\w-]+\.\w+", MAIL), [], "no address is written here")
        call = block(MAIL, 'module "costume_identity_mail_stage"')
        self.assertRegex(call, r"(?m)^  person\s+= lower\(nonsensitive\(local\.people\.owner\)\)$")
        self.assertRegex(call, r"only_to\s+= local\.costume_accounts_stage_mail\.only_to")
        self.assertRegex(call, r"configuration_set_arn = aws_sesv2_configuration_set\.costume_accounts_stage\[each\.key\]\.arn")
        made = resource(MAIL, "aws_sesv2_configuration_set", "costume_accounts_stage")
        self.assertIn("sending_enabled = false", made)
        self.assertIn("ignore_changes = [sending_options, delivery_options]", made)
        self.assertIn("configuration_set_name = aws_sesv2_configuration_set.costume_accounts_stage[each.key].configuration_set_name",
                      resource(MAIL, "aws_sesv2_email_identity", "costume_accounts_stage"))

    def test_the_mail_guard_protects_role_set_and_domain_from_the_dolphin_account(self):
        guard = resource(MAIL, "aws_organizations_policy", "costume_accounts_stage_mail_guard")
        self.assertIn('type        = "SERVICE_CONTROL_POLICY"', guard)
        self.assertIn("depends_on  = [aws_organizations_organization.security]", guard)
        attach = resource(MAIL, "aws_organizations_policy_attachment", "costume_accounts_stage_mail_guard")
        self.assertIn("target_id = local.dolphin_account_id", attach)
        for token in (
            '"iam:PassRole"',
            '"iam:UpdateAssumeRolePolicy"',
            '"ses:PutConfigurationSet*"',
            '"ses:PutEmailIdentity*"',
            '"ses:DeleteIdentity"',
            '"ses:PutIdentityPolicy"',
            '"ses:DeleteIdentityPolicy"',
            '"ses:SetIdentity*"',
            '"ses:UpdateConfigurationSetSendingEnabled"',
            '"ses:Send*"',
            "local.costume_accounts_stage_admin_role_arn",
            "local.costume_accounts_stage_mail_role_arn",
        ):
            self.assertIn(token, MAIL)
        for kind, name in (
            ("aws_sesv2_configuration_set", "costume_accounts_stage"),
            ("aws_sesv2_email_identity", "costume_accounts_stage"),
        ):
            self.assertIn("depends_on             = [aws_organizations_policy_attachment.costume_accounts_stage_mail_guard]",
                          resource(MAIL, kind, name))
        self.assertIn("depends_on = [aws_organizations_policy_attachment.costume_accounts_stage_mail_guard]",
                      block(MAIL, 'module "costume_identity_mail_stage"'))


if __name__ == "__main__":
    unittest.main(buffer=True)
