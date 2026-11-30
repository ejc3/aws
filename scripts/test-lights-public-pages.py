#!/usr/bin/env python3
"""lights-public-pages.tf: exactly three paths of lights-stage skip Access, the privacy policy, the support page and
the visitor page under /v/ (#1181), through one bypass policy attached to this application alone."""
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


if __name__ == "__main__":
    unittest.main(buffer=True)
