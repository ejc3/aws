#!/usr/bin/env python3
"""lights-public-pages.tf: exactly three paths of lights-stage skip Access, the privacy policy, the support page and
the visitor page under /v/ (#1181), through one bypass policy attached to this application alone; and, through one of its
own, the one file by which Apple knows the app."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "lights-public-pages.tf").read_text()
EVERYTHING = "\n".join(path.read_text() for path in sorted(ROOT.glob("*.tf")))


def block(kind, name):
    m = re.search(r'^resource "%s" "%s" \{\n(.*?)^\}' % (kind, name), TF, re.M | re.S)
    assert m, (kind, name)
    return m.group(1)


class PublicPagesTests(unittest.TestCase):
    def test_exactly_privacy_support_and_the_visitor_page_are_public(self):
        pages = re.search(r"lights_public_pages = \[(.*?)\]", TF, re.S).group(1)
        self.assertEqual(re.findall(r'"([^"]+)"', pages), [
            "${local.lights_stage_hostname}/privacy",
            "${local.lights_stage_hostname}/support",
            "${local.lights_stage_hostname}/v/*",
        ])

    def test_one_bypass_policy_on_this_application_only(self):
        app = block("cloudflare_zero_trust_access_application", "lights_public_pages")
        self.assertIn("destinations = [for uri in local.lights_public_pages : { type = \"public\", uri = uri }]", app)
        policy = block("cloudflare_zero_trust_access_policy", "lights_public_pages")
        self.assertIn('decision   = "bypass"', policy)
        self.assertIn("include    = [{ everyone = {} }]", policy)
        self.assertEqual(EVERYTHING.count("cloudflare_zero_trust_access_policy.lights_public_pages.id"), 1)

    def test_of_well_known_the_apps_association_file_alone_is_public(self):
        self.assertIn('  lights_stage_app_site = "${local.lights_stage_hostname}/.well-known/apple-app-site-association"\n', TF)
        app = block("cloudflare_zero_trust_access_application", "lights_stage_app_site")
        self.assertIn("  domain       = local.lights_stage_app_site\n", app)
        self.assertIn('  destinations = [{ type = "public", uri = local.lights_stage_app_site }]\n', app)
        self.assertEqual(re.findall(r"id\s*=\s*(\S+)", app.split("policies = [", 1)[1]), ["cloudflare_zero_trust_access_policy.lights_stage_app_site.id"])
        self.assertIn("depends_on = [cloudflare_zero_trust_access_application.lights_stage_smoke]", app)
        policy = block("cloudflare_zero_trust_access_policy", "lights_stage_app_site")
        self.assertIn('decision   = "bypass"', policy)
        self.assertEqual(EVERYTHING.count("cloudflare_zero_trust_access_policy.lights_stage_app_site.id"), 1)
        # the application's two uses of the address, and no other of the file's
        self.assertEqual(EVERYTHING.count("local.lights_stage_app_site"), 2)
        self.assertEqual(TF.count("/.well-known/"), 1)


if __name__ == "__main__":
    unittest.main(buffer=True)
