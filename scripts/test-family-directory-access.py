#!/usr/bin/env python3
"""family-directory-access.tf, family-directory-site.tf: Family's staging server has an Access token of its own for the directory, let in to the addresses the
server calls and to nothing else, held for administration alone, and renewed before it ends. So has its website, for the app's addresses."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "family-directory-access.tf").read_text()
SCRIPT = (ROOT / "scripts/family-note-key.mjs").read_text()
EVERYTHING = "\n".join(path.read_text() for path in sorted(ROOT.glob("*.tf")))
ACCESS, POLICY, TOKEN = ("cloudflare_zero_trust_access_" + kind for kind in ("application", "policy", "service_token"))


def code(text):
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


def block(kind, name, text=TF):
    m = re.search(r'^resource "%s" "%s" \{\n(.*?)^\}' % (kind, name), code(text), re.M | re.S)
    assert m, (kind, name)
    return m.group(1)


def policies(app):
    return re.findall(r"id\s*=\s*cloudflare_zero_trust_access_policy\.(\w+)\.id,?\s+precedence\s*=\s*(\d+)", app)


class Door(unittest.TestCase):
    def test_the_token_is_let_in_to_three_addresses_and_nowhere_else(self):
        app = block(ACCESS, "family_directory_server")
        paths = re.search(r"family_directory_server_paths = \[(.*?)\]", code(TF)).group(1)
        self.assertEqual(re.findall(r'"([^"]*)"', paths), ["v1/family", "v1/keys/public", "v1/keys/request"])
        self.assertIn('for path in local.family_directory_server_paths : { type = "public", uri = "${local.family_identity_stage_hostname}/${path}" }', app)
        self.assertIn('domain           = "${local.family_identity_stage_hostname}/${local.family_directory_server_paths[0]}"', app)
        self.assertNotIn("*", app)
        policy = block(POLICY, "family_directory_server")
        self.assertIn('decision         = "non_identity"', policy)
        self.assertEqual(re.findall(r"token_id = (\S+)", policy), [TOKEN + ".family_directory_server.id"])
        self.assertEqual(code(EVERYTHING).count(TOKEN + ".family_directory_server.id"), 1)
        self.assertEqual(code(EVERYTHING).count(POLICY + ".family_directory_server.id"), 1)
        self.assertNotRegex(code(TF), r'"bypass"|everyone')

    def test_whoever_reached_these_addresses_still_does(self):
        host = policies(block(ACCESS, "family_identity_stage_host", (ROOT / "family-identity-stage.tf").read_text()))
        own = policies(block(ACCESS, "family_directory_server"))
        self.assertEqual(own[:4], host[:4])
        self.assertEqual(own[4:], [("family_directory_server", "5")])


class Values(unittest.TestCase):
    def test_both_halves_are_in_one_container_for_administration_and_in_no_output(self):
        version = block("aws_secretsmanager_secret_version", "family_directory_access")
        self.assertEqual(re.findall(r"(\w+)\s+= %s\.family_directory_server\.(client_id|client_secret)\n" % TOKEN, version),
                         [("FAMILY_DIRECTORY_ACCESS_ID", "client_id"), ("FAMILY_DIRECTORY_ACCESS_SECRET", "client_secret")])
        self.assertIn("depends_on = [aws_secretsmanager_secret_policy.family_directory_access]", version)
        policy = block("aws_secretsmanager_secret_policy", "family_directory_access")
        for part in ('Effect    = "Deny"', 'Principal = "*"', "secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue",
                     '"aws:PrincipalArn" = local.games_mp_admin_principals', "block_public_policy = true"):
            self.assertIn(part, policy)
        self.assertEqual(code(EVERYTHING).count(TOKEN + ".family_directory_server.client_secret"), 1)
        self.assertNotIn('output "', TF)

    def test_the_script_reads_that_container_and_those_names(self):
        self.assertIn('ACCESS_CONTAINER = "family-stage/directory-access"', SCRIPT)
        self.assertRegex(block("aws_secretsmanager_secret", "family_directory_access"), r'name\s+= "family-stage/directory-access"')
        for name in ("FAMILY_DIRECTORY_ACCESS_ID", "FAMILY_DIRECTORY_ACCESS_SECRET"):
            self.assertIn(name + ": /", SCRIPT)

    def test_it_ends_with_a_warning_and_is_renewed_not_replaced(self):
        token = block(TOKEN, "family_directory_server")
        self.assertIn('duration   = "8760h"', token)
        self.assertIn("prevent_destroy = true", token)
        self.assertIn('timecmp(plantimestamp(), timeadd(%s.family_directory_server.expires_at, "-1440h")) < 0' % TOKEN, TF)


class Website(unittest.TestCase):
    """The same for the website, checked by what differs: with these names put back, the two files make the same things."""

    SITE = (ROOT / "family-directory-site.tf").read_text()

    def same(self, kind, *swap):
        name = lambda n: n if kind.startswith("cloudflare") else n.replace("directory_server", "directory_access")
        a, b = block(kind, name("family_directory_server")), block(kind, "family_directory_site", self.SITE)
        b = b.replace("family_directory_site", name("family_directory_server"))
        for was, now in swap:
            self.assertIn(was, b)
            b = b.replace(was, now)
        self.assertEqual(re.sub(r"\s+", " ", b), re.sub(r"\s+", " ", a))

    def test_the_token_its_policy_and_who_reads_it(self):
        self.same(TOKEN, ("family-stage-website-directory", "family-stage-server-directory"))
        self.same(POLICY, ("Family's website", "Family's own server"))
        self.same("aws_secretsmanager_secret_policy")
        version = block("aws_secretsmanager_secret_version", "family_directory_site", self.SITE)
        self.assertEqual(re.findall(r"(\w+)\s+= %s\.family_directory_site\.(client_id|client_secret)\n" % TOKEN, version),
                         [("FAMILY_DIRECTORY_ACCESS_ID", "client_id"), ("FAMILY_DIRECTORY_ACCESS_SECRET", "client_secret")])
        self.assertIn("depends_on = [aws_secretsmanager_secret_policy.family_directory_site]", version)
        self.assertIn('timecmp(plantimestamp(), timeadd(%s.family_directory_site.expires_at, "-1440h")) < 0' % TOKEN, self.SITE)

    def test_it_opens_the_apps_addresses_and_nowhere_else(self):
        self.assertIn('family_directory_site_path = "v1/app"', code(self.SITE))
        app = block(ACCESS, "family_directory_site", self.SITE)
        address = "${local.family_identity_stage_hostname}/${local.family_directory_site_path}"
        self.assertEqual(re.findall(r'(?:uri|domain)\s*= "([^"]*)"', app), [address] * 2)
        server = policies(block(ACCESS, "family_directory_server"))
        self.assertEqual(policies(app), server[:4] + [("family_directory_site", "5")])
        for thing in (TOKEN + ".family_directory_site.id", POLICY + ".family_directory_site.id", TOKEN + ".family_directory_site.client_secret"):
            self.assertEqual(code(EVERYTHING).count(thing), 1)


if __name__ == "__main__":
    unittest.main(buffer=True)
