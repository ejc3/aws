#!/usr/bin/env python3
"""family-rehearsal-mail.tf: the stand-in for the rehearsal's mails is off until it is switched on, has one address with all of it behind Access,
admits one token of its own and nobody else, and only the filling program's environment has that token."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "family-rehearsal-mail.tf").read_text()
CODE = "\n".join(l for l in TF.splitlines() if not l.lstrip().startswith("#"))
OTHERS = "\n".join(p.read_text() for p in sorted(ROOT.glob("*.tf")) if p.name != "family-rehearsal-mail.tf")
BLOCKS = re.findall(r'^resource "(\w+)" "(\w+)" \{\n(.*?)^\}', CODE, re.M | re.S)


def block(kind, name="family_rehearsal_mail"):
    found = [body for k, n, body in BLOCKS if (k, n) == (kind, name)]
    assert len(found) == 1, (kind, name)
    return found[0]


class MailTests(unittest.TestCase):
    def test_every_resource_is_made_only_when_it_is_switched_on(self):
        self.assertRegex(CODE, r"family_rehearsal_mail_on = local\.family_rehearsal_mail\.enabled \? 1 : 0")
        self.assertEqual(len(BLOCKS), 8)
        for kind, name, body in BLOCKS:
            self.assertRegex(body, r"count\s+= local\.family_rehearsal_mail_on\n", (kind, name))

    def test_all_of_it_is_behind_access_and_admits_its_own_token_alone(self):
        host = block("cloudflare_zero_trust_access_application")
        self.assertEqual(re.findall(r"id = cloudflare_zero_trust_access_policy\.(\w+)", host), ["family_rehearsal_mail"])
        self.assertEqual(re.findall(r"uri = (\S+)", host), ["local.family_rehearsal_mail.hostname"])
        policy = block("cloudflare_zero_trust_access_policy")
        self.assertEqual(re.findall(r"access_service_token\.(\w+)", policy), ["family_rehearsal_mail"])
        self.assertRegex(policy, r'decision\s+= "non_identity"')
        self.assertNotRegex(CODE, r'"bypass"|everyone')
        # its token opens nothing else
        self.assertNotIn("family_rehearsal_mail", OTHERS)

    def test_it_is_protected_and_has_no_other_address_before_it_is_routed(self):
        domain = block("cloudflare_workers_custom_domain")
        self.assertIn("cloudflare_zero_trust_access_application.family_rehearsal_mail", domain)
        self.assertIn("cloudflare_workers_script_subdomain.family_rehearsal_mail", domain)
        off = block("cloudflare_workers_script_subdomain")
        self.assertRegex(off, r"enabled\s+= false")
        self.assertRegex(off, r"previews_enabled = false")

    def test_only_the_filling_programs_environment_has_the_token(self):
        places = re.findall(r"^\s+environment\s+= (.*)$", CODE, re.M)
        self.assertEqual(set(places), {"github_repository_environment.family_identity_rehearsal[0].environment"})
        self.assertEqual(len(places), 3)


if __name__ == "__main__":
    unittest.main()
