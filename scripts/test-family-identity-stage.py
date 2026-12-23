#!/usr/bin/env python3
"""family-identity-stage.tf: Family's staging identity service has one address, all of it behind Access before it is routed,
with exactly the two federation documents AWS reads open, and a check token no other hostname admits."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "family-identity-stage.tf").read_text()
STAGE = (ROOT / "workers-stage.tf").read_text()
EVERYTHING = "\n".join(path.read_text() for path in sorted(ROOT.glob("*.tf")))
ACCESS = "cloudflare_zero_trust_access_application"
POLICY = "cloudflare_zero_trust_access_policy"
TOKEN = "cloudflare_zero_trust_access_service_token.family_identity_stage_check"


def code(text):
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


def block(text, kind, name):
    m = re.search(r'^resource "%s" "%s" \{\n(.*?)^\}' % (kind, name), code(text), re.M | re.S)
    assert m, (kind, name)
    return m.group(1)


def policies(app):
    return re.findall(r"id\s*=\s*cloudflare_zero_trust_access_policy\.(\w+)\.id,?\s+precedence\s*=\s*(\d+)", app)


class AccessTests(unittest.TestCase):
    def test_only_the_two_federation_documents_skip_the_sign_in(self):
        self.assertIn('family_identity_stage_hostname = "family-identity-stage.dolphin-labs.dev"', code(TF))
        paths = re.search(r"family_identity_stage_public_paths = \[(.*?)\]", code(TF), re.S).group(1)
        self.assertEqual(re.findall(r'"([^"]*)"', paths),
                         ["aws-federation/.well-known/jwks.json", "aws-federation/.well-known/openid-configuration"])
        app = block(TF, ACCESS, "family_identity_stage_federation")
        self.assertIn('domain     = "${local.family_identity_stage_hostname}/${local.family_identity_stage_public_paths[0]}"', app)
        self.assertIn('for path in local.family_identity_stage_public_paths : { type = "public", uri = "${local.family_identity_stage_hostname}/${path}" }', app)
        self.assertNotIn("*", app)
        self.assertEqual(policies(app), [("family_identity_stage_federation", "1")])
        bypass = block(TF, POLICY, "family_identity_stage_federation")
        self.assertIn('decision   = "bypass"', bypass)
        self.assertIn("everyone = {}", bypass)
        # the other is the switch's below
        self.assertEqual(len(re.findall(r'decision\s*= "bypass"', code(TF))), 2)
        self.assertEqual(code(EVERYTHING).count(POLICY + ".family_identity_stage_federation.id"), 1)

    def test_the_whole_host_is_protected_and_before_it_is_routed(self):
        host = block(TF, ACCESS, "family_identity_stage_host")
        self.assertIn("domain           = local.family_identity_stage_hostname", host)
        self.assertIn('{ type = "public", uri = local.family_identity_stage_hostname }', host)
        self.assertIn("prevent_destroy = true", host)
        stage = policies(block(STAGE, ACCESS, "workers_stage"))
        self.assertTrue(stage)
        self.assertEqual(policies(host), stage + [("family_identity_stage_check", "4")])
        domain = block(TF, "cloudflare_workers_custom_domain", "family_identity_stage")
        self.assertIn("service    = local.family_identity_stage_worker", domain)
        before = domain.split("depends_on = [", 1)[1].split("]", 1)[0]
        self.assertEqual(re.findall(r"\S+(?=,)", before),
                         [ACCESS + ".family_identity_stage_host", "cloudflare_workers_script_subdomain.family_identity_stage"])
        self.assertIn("prevent_destroy = true", domain)
        self.assertIn('family_identity_stage_worker   = "family-identity-stage"', code(TF))
        self.assertIn("depends_on = [cloudflare_workers_custom_domain.family_identity_stage]",
                      block(TF, ACCESS, "family_identity_stage_federation"))

    def test_the_worker_gets_no_other_address(self):
        self.assertNotRegex(code(TF), r"cloudflare_workers_(route|script)\b")
        self.assertNotIn('"family-identity-stage"', STAGE)
        off = block(TF, "cloudflare_workers_script_subdomain", "family_identity_stage")
        self.assertIn("script_name      = local.family_identity_stage_worker", off)
        self.assertRegex(off, r"\benabled\s*= false")
        self.assertRegex(off, r"previews_enabled\s*= false")
        # the import, the switches and the custom domain
        self.assertEqual(code(EVERYTHING).count("local.family_identity_stage_worker"), 3)

    def test_no_other_access_application_in_the_stack_names_this_host(self):
        apps = re.findall(r'^resource "%s" "(\w+)" \{\n(.*?)^\}' % ACCESS, code(EVERYTHING), re.M | re.S)
        naming = [name for name, body in apps if "family_identity_stage_hostname" in body or "family-identity-stage" in body]
        self.assertEqual(sorted(naming), ["family_identity_stage_federation", "family_identity_stage_host",
                                          "family_identity_stage_operator", "family_identity_stage_people"])

    def test_the_check_token_opens_this_hostname_alone(self):
        policy = block(TF, POLICY, "family_identity_stage_check")
        self.assertIn('decision         = "non_identity"', policy)
        self.assertEqual(re.findall(r"token_id = (\S+)", policy), [TOKEN + ".id"])
        self.assertEqual(code(EVERYTHING).count(TOKEN + ".id"), 1)
        self.assertEqual(code(EVERYTHING).count(POLICY + ".family_identity_stage_check.id"), 1)


class PeopleTests(unittest.TestCase):
    """The service's own routes without the Access sign-in: off until the owner says yes."""
    SWITCH = "count      = local.family_identity_stage_answers_people ? 1 : 0"

    def test_it_is_off(self):
        self.assertEqual(re.findall(r"family_identity_stage_answers_people = (\w+)", code(EVERYTHING)), ["false"])

    def test_on_it_opens_the_services_own_routes_and_nothing_else(self):
        policy = block(TF, POLICY, "family_identity_stage_people")
        app = block(TF, ACCESS, "family_identity_stage_people")
        for made in (policy, app):
            self.assertIn(self.SWITCH, made)
        self.assertIn('decision   = "bypass"', policy)
        self.assertEqual(re.findall(r'(?:uri|domain)\s*= "([^"]*)"', app), ["${local.family_identity_stage_hostname}/v1"] * 2)
        self.assertEqual(code(EVERYTHING).count(POLICY + ".family_identity_stage_people[0].id"), 1)

    def test_the_operators_routes_stay_behind_the_sign_in_and_are_protected_first(self):
        app = block(TF, ACCESS, "family_identity_stage_operator")
        self.assertRegex(app, r"count\s+= local\.family_identity_stage_answers_people \? 1 : 0")
        self.assertEqual(re.findall(r'(?:uri|domain)\s*= "([^"]*)"', app), ["${local.family_identity_stage_hostname}/v1/operator"] * 2)
        self.assertRegex(app, r"policies\s+= " + re.escape(ACCESS) + r"\.family_identity_stage_host\.policies\n")
        self.assertIn(f"depends_on = [{ACCESS}.family_identity_stage_operator]", block(TF, ACCESS, "family_identity_stage_people"))


class GitHubTests(unittest.TestCase):
    def test_the_token_is_held_by_the_main_only_deploy_environment_and_nowhere_else(self):
        for name, secret, half in (("family_identity_stage_check_id", "FAMILY_IDENTITY_STAGE_ACCESS_CLIENT_ID", "client_id"),
                                   ("family_identity_stage_check_secret", "FAMILY_IDENTITY_STAGE_ACCESS_CLIENT_SECRET", "client_secret")):
            sec = block(TF, "github_actions_environment_secret", name)
            self.assertIn('secret_name     = "%s"' % secret, sec)
            self.assertIn("provider        = github.dolphin_labs_ci", sec)
            self.assertIn("github_repository_environment.dolphin_labs_cloudflare_deploy.environment", sec)
            self.assertRegex(sec, r"(?m)^  plaintext_value\s*= %s$" % re.escape(f"{TOKEN}.{half}"))
            self.assertEqual(code(EVERYTHING).count(f"{TOKEN}.{half}"), 1)

    def test_the_address_is_announced_only_once_everything_it_checks_is_there(self):
        var = block(TF, "github_actions_environment_variable", "family_identity_stage_url")
        self.assertIn('variable_name = "FAMILY_IDENTITY_STAGE_URL"', var)
        self.assertIn('value         = "https://${local.family_identity_stage_hostname}"', var)
        for needed in (ACCESS + ".family_identity_stage_federation",
                       "github_actions_environment_secret.family_identity_stage_check_id",
                       "github_actions_environment_secret.family_identity_stage_check_secret"):
            self.assertIn(needed, var.split("depends_on", 1)[1])


if __name__ == "__main__":
    unittest.main(buffer=True)
