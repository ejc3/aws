#!/usr/bin/env python3
"""Family's production website (family-web-production.tf, family-stage-public.tf): off, the name before the login comes
off, and a policy always attached. Offline; that Cloudflare does it is looked at from outside after each step
(dolphin-labs apps/family/web/scripts/production-look.mjs).

Run from the repo root:  python3 -S -B scripts/test-family-web-production.py
"""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]


def code(name):
    return "\n".join(l for l in (ROOT / name).read_text().splitlines() if not l.lstrip().startswith("#"))


WEB, PAGES = code("family-web-production.tf"), code("family-stage-public.tf")


class WebTests(unittest.TestCase):
    def test_everything_is_off(self):
        for switch in ("trial", "named", "open"):
            self.assertRegex(WEB, r"family_web_production_%s\s+= false\n" % switch)

    def test_the_name_goes_to_the_website_only_by_its_switch(self):
        self.assertIn("service    = local.family_web_production_named ? local.family_web_production_worker : "
                      "cloudflare_workers_script.family_public_pages.script_name", PAGES)

    def test_the_login_comes_off_only_after_the_name_and_a_policy_is_always_there(self):
        app = re.search(r'^resource "cloudflare_zero_trust_access_application" "family_stage_public_host" \{\n(.*?)^\}',
                        PAGES, re.M | re.S)[1]
        self.assertIn("!local.family_web_production_open || local.family_web_production_named", app)
        closed = app.split("] : [")[1]
        for policy in ("cc_games_allowed", "cc_games_service", "workers_stage_agents"):
            self.assertIn(policy, closed)
        self.assertIn("family_stage_public_pages", app.split("] : [")[0])


if __name__ == "__main__":
    unittest.main()
