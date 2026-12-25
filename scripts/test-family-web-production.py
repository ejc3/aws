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
        for switch in ("trial", "named", "open", "visitor_keys"):
            self.assertRegex(WEB, r"family_web_production_%s\s+= false\n" % switch)

    def test_the_name_is_taken_by_a_route_so_the_custom_domain_is_never_replaced(self):
        route = re.search(r'^resource "cloudflare_workers_route" "family_web" \{\n(.*?)^\}', WEB, re.M | re.S)[1]
        self.assertIn("local.family_web_production_named ? 1 : 0", route)
        self.assertIn('contains(keys(local.family_stage_public_digests), "about")', route)
        domain = re.search(r'^resource "cloudflare_workers_custom_domain" "family_stage_public" \{\n(.*?)^\}',
                           PAGES, re.M | re.S)[1]
        self.assertNotIn("family_web", domain)

    def test_open_needs_the_name_the_visitor_keys_and_the_limit_and_a_policy_is_always_there(self):
        app = re.search(r'^resource "cloudflare_zero_trust_access_application" "family_stage_public_host" \{\n(.*?)^\}',
                        PAGES, re.M | re.S)[1]
        for needed in ("family_web_production_named", "family_web_production_visitor_keys", "family_production_public_enabled"):
            self.assertIn("local.%s" % needed, app.split("precondition")[1])
        closed = app.split("] : [")[1]
        for policy in ("cc_games_allowed", "cc_games_service", "workers_stage_agents"):
            self.assertIn(policy, closed)
        self.assertIn("family_stage_public_pages", app.split("] : [")[0])


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
