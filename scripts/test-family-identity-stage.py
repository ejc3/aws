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
        # the whole of it, so that nothing can stand beside the two
        self.assertIn("""  destinations = [
    for path in local.family_identity_stage_public_paths : { type = "public", uri = "${local.family_identity_stage_hostname}/${path}" }
  ]
""", app)
        self.assertEqual(re.findall(r"^  (\w+)", app, re.M), ["account_id", "name", "type", "domain", "destinations", "policies", "depends_on"])
        self.assertNotIn("*", app)
        self.assertEqual(policies(app), [("family_identity_stage_federation", "1")])
        bypass = block(TF, POLICY, "family_identity_stage_federation")
        self.assertIn('decision   = "bypass"', bypass)
        self.assertIn("everyone = {}", bypass)
        # the other is for the addresses named one by one, below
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
        # and the outside watcher's, only once that is on
        self.assertIn('[for env in ["stage"] : { id = cloudflare_zero_trust_access_policy.family_outside_identity[env].id, precedence = 5 } if local.family_outside_identity[env].enabled],', host)
        watcher = (ROOT / "family-outside-identity.tf").read_text()  # the outside watcher's, admitted nowhere else
        self.assertIn('decision         = "non_identity"', watcher)
        self.assertEqual(re.findall(r"token_id = (\S+)", watcher),
                         ["cloudflare_zero_trust_access_service_token.family_outside_identity[each.key].id"])
        self.assertEqual(code(EVERYTHING).count(POLICY + ".family_outside_identity["), 1)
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
        self.assertEqual(sorted(naming), ["family_directory_server", "family_directory_site", "family_identity_stage_federation",
                                          "family_identity_stage_host", "family_identity_stage_people"])

    def test_the_check_token_opens_this_hostname_alone(self):
        policy = block(TF, POLICY, "family_identity_stage_check")
        self.assertIn('decision         = "non_identity"', policy)
        self.assertEqual(re.findall(r"token_id = (\S+)", policy), [TOKEN + ".id"])
        self.assertEqual(code(EVERYTHING).count(TOKEN + ".id"), 1)
        # on the host, and on those for a few of its own paths (family-directory-access.tf, family-directory-site.tf)
        self.assertEqual(code(EVERYTHING).count(POLICY + ".family_identity_stage_check.id"), 3)
        for file, name in (("family-identity-stage.tf", "family_identity_stage_host"), ("family-directory-access.tf", "family_directory_server"),
                           ("family-directory-site.tf", "family_directory_site")):
            self.assertIn(("family_identity_stage_check", "4"), policies(block((ROOT / file).read_text(), ACCESS, name)))


class PeopleTests(unittest.TestCase):
    """The service's own addresses without the Access sign-in, each by itself. The owner agreed to it for staging, to some on 2026-12-23 and more on 2026-12-24."""

    def test_none_is_open_yet(self):
        self.assertEqual(re.findall(r"family_identity_stage_people_paths = (.*)", code(EVERYTHING)), ["[]"])

    def test_one_that_is_named_opens_itself_alone(self):
        policy = block(TF, POLICY, "family_identity_stage_people")
        app = block(TF, ACCESS, "family_identity_stage_people")
        self.assertIn("count      = length(local.family_identity_stage_people_paths) > 0 ? 1 : 0", policy)
        self.assertIn('decision   = "bypass"', policy)
        self.assertIn("for_each   = toset(local.family_identity_stage_people_paths)", app)
        self.assertEqual(re.findall(r'(?:uri|domain)\s*= "([^"]*)"', app), ["${local.family_identity_stage_hostname}/${each.value}"] * 2)
        self.assertEqual(re.findall(r"^  (\w+)", app, re.M), ["for_each", "account_id", "name", "type", "domain", "destinations", "policies", "depends_on", "lifecycle"])
        self.assertEqual(code(EVERYTHING).count(POLICY + ".family_identity_stage_people[0].id"), 1)
        self.assertEqual(code(EVERYTHING).count("family_identity_stage_people_paths"), 3)

    def test_only_what_the_owner_agreed_to_may_be_named(self):
        app = block(TF, ACCESS, "family_identity_stage_people")
        self.assertRegex(app, r"precondition \{\n\s+condition     = contains\(local\.family_identity_stage_agreed_paths, each\.value\)\n")
        agreed = re.search(r'family_identity_stage_agreed_paths = \[for name in concat\(\n(.*?)\n  \) : "v1/app/\$\{name\}"\]', TF, re.S).group(1)
        lists = re.findall(r'^    # (\S+): .*\n    \[(.*)\],$', agreed, re.M)
        self.assertEqual(len(agreed.splitlines()), 2 * len(lists), "every list has its date above it, and there is nothing else")
        said = [(day, re.findall(r'"([^"]*)"', names)) for day, names in lists]
        self.assertEqual(said, [
            ("2026-12-23", ["signin-nonce", "signin-provider", "signin-code-ask", "signin-code-use", "signup", "refresh", "signout", "me", "tokens"]),
            ("2026-12-24", ["change-list", "change-stop", "sign-in-list", "sign-in-name", "sign-in-end", "sign-in-others-end"]),
            ("2026-12-24", ["household-new", "household-family", "household-read", "keys"]),
        ])
        names = [name for _, more in said for name in more]
        self.assertEqual(len(names), len(set(names)))
        for name in names:
            self.assertRegex(name, r"\A[a-z]+(-[a-z]+)*\Z")
            self.assertEqual([other for other in names if other.startswith(name)], [name], "none is the beginning of another")


class ShownAddressTests(unittest.TestCase):
    def test_our_agents_read_the_shown_addresses_with_exactly_the_readers_of_their_token(self):
        self.assertIn('name        = "workers-stage-agents/family-identity-review"', block(TF, "aws_secretsmanager_secret", "family_identity_stage_review"))
        policy = " ".join(block(TF, "aws_secretsmanager_secret_policy", "family_identity_stage_review").split())
        token, here = "aws_secretsmanager_secret.stage_workers_agent_access.arn", "aws_secretsmanager_secret.family_identity_stage_review.arn"
        self.assertTrue(policy.endswith(f"policy = replace(aws_secretsmanager_secret_policy.stage_workers_agent_access.policy, {token}, {here})"))
        # so the token's names its secret by that alone, in every statement, and denies everybody else
        source = block(STAGE, "aws_secretsmanager_secret_policy", "stage_workers_agent_access")
        self.assertEqual(re.findall(r"Resource\s*= (\S+)", source), [token] * 3)
        self.assertEqual(re.findall(r'Effect\s*= "(\w+)"', source), ["Allow", "Allow", "Deny"])
        # its value is the script's alone: none in Terraform's state
        self.assertNotIn("aws_secretsmanager_secret_version", code(TF))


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
