#!/usr/bin/env python3
"""Family production's public addresses (family-production-public.tf): off, in the right order, exactly two hosts, and one limit
that reaches only Family's sign-in calls. Offline; that Cloudflare does it is checked after the launch (README).

Run from the repo root:  python3 -S -B scripts/test-family-production-public.py
"""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
TF = (ROOT / "family-production-public.tf").read_text()
CODE = "\n".join(line for line in TF.splitlines() if not line.lstrip().startswith("#"))


def block(kind, name):
    return re.search(r'^resource "%s" "%s" \{\n(.*?)^\}' % (kind, name), CODE, re.M | re.S)[1]


class PublicTests(unittest.TestCase):
    def test_off_until_the_owner_says_so_and_then_all_of_it(self):
        self.assertRegex(CODE, r"family_production_public_enabled = false\n")
        self.assertEqual(len(re.findall(r'^resource "', CODE, re.M)), 4)
        self.assertIn("family_production_public_hosts = local.family_production_public_enabled ? {", CODE)
        for kind, name in (("cloudflare_dns_record", "family_production"), ("cloudflare_zero_trust_access_application", "family_production_public")):
            self.assertRegex(block(kind, name), r"for_each\s+= local\.family_production_public_hosts\n")
        self.assertRegex(block("cloudflare_zero_trust_access_policy", "family_production_public"), r"count\s+= local\.family_production_public_enabled \? 1 : 0\n")
        self.assertRegex(block("cloudflare_ruleset", "family_production_sign_in_limit"), r"count\s+= local\.family_rate_limit_on \? 1 : 0\n")
        self.assertIn("family_rate_limit_on = local.family_production_public_enabled || local.family_stage_sync_limit_enabled", CODE)
        self.assertRegex(CODE, r"family_stage_sync_limit_enabled = false\n")

    def test_two_hosts_and_no_other(self):
        self.assertEqual(re.findall(r"host = local\.(\w+), tunnel = module\.family_prod_account\.production_tunnels\.(\w+)", CODE),
                         [("family_production_api_host", "api"), ("family_production_sync_host", "sync")])
        application = block("cloudflare_zero_trust_access_application", "family_production_public")
        self.assertRegex(application, r"domain\s+= each\.value\.host\n")
        self.assertRegex(application, r'destinations\s+= \[\{ type = "public", uri = each\.value\.host \}\]')
        self.assertNotIn("*", CODE.replace("[*]", ""))  # no wildcard: only these two leave the previews' sign-in
        ingress = (ROOT / "family-production-ingress.tf").read_text()
        for host in ("family-api", "family-live"):
            self.assertIn(f'"{host}.dolphin-labs.dev"', ingress)

    def test_the_fence_then_the_record_then_the_bypass(self):
        record = block("cloudflare_dns_record", "family_production")
        self.assertIn("depends_on = [cloudflare_ruleset.family_production_sign_in_limit]", record)
        self.assertIn("each.value.tunnel != null", record)
        self.assertRegex(record, r"proxied\s+= true\n")  # past Cloudflare there is no limit and no tunnel
        self.assertIn("depends_on = [cloudflare_dns_record.family_production]", block("cloudflare_zero_trust_access_application", "family_production_public"))

    def test_the_limit_is_one_the_free_plan_has_and_reaches_only_sign_in(self):
        rule = block("cloudflare_ruleset", "family_production_sign_in_limit")
        self.assertEqual(rule.count("expression"), 1)
        self.assertIn('expression  = join(" or ", local.family_rate_limit_paths)\n', rule)
        paths = re.findall(r'"\(starts_with\(http\.request\.uri\.path, \\"([^"\\]+)\\"\)\)"', CODE)
        self.assertEqual(paths, ["/family/v1/native/", "/sync/v"])
        # the sign-in calls alone and 60, until the sync switch is on
        self.assertIn('local.family_stage_sync_limit_enabled ? ["(starts_with(http.request.uri.path, \\"/sync/v\\"))"] : [],', CODE)
        self.assertIn("family_rate_limit_requests = local.family_stage_sync_limit_enabled ? 300 : 60\n", CODE)
        for setting in ("period              = 10\n", "requests_per_period = local.family_rate_limit_requests\n", "mitigation_timeout  = 10\n", '"ip.src", "cf.colo.id"', 'action      = "block"'):
            self.assertIn(setting, rule)
        expression = '(starts_with(http.request.uri.path, "%s"))' % paths[0]
        # the website's own sign-in calls, which the API serves only with the Worker's signature (dolphin-labs): the tunnel carries them, and
        # they stay out of the limit, since they come for all its visitors
        limited = re.search(r'starts_with\(http\.request\.uri\.path, "([^"]+)"\)', expression)[1]
        accounts = (ROOT / "family-production-accounts.tf").read_text()
        carried, refused = (re.search(r'\n\s+%s\s+= "(.*)"\n' % name, accounts)[1] for name in ("api_path_regex", "denied_path_regex"))
        for path in ("/family/v1/site/email/start", "/family/v1/site/email/verify"):
            self.assertFalse(path.startswith(limited), path)
            self.assertRegex(path, carried)
            self.assertNotRegex(path, refused)
        # a zone has one ruleset of this kind: a second in this repository would fight over it
        zone = [p.name for p in ROOT.glob("*.tf") for body in re.findall(r'^resource "cloudflare_ruleset" "\w+" \{\n(.*?)^\}', p.read_text(), re.M | re.S)
                if "http_ratelimit" in body and "var.dolphin_zone_id" in body]
        self.assertEqual(zone, ["family-production-public.tf"])


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
