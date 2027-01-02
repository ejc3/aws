#!/usr/bin/env python3
"""lights-test-people.tf: eight made-up people may sign in to Lights' staging site and its agent server, and nowhere else, by the code
Cloudflare Access mails them. Their mail goes to the one Worker file the other test inboxes run, behind our agents' token alone. One
switch takes it all back. No address is in a file."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def code(text):
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


FILES = {path.name: code(path.read_text()) for path in sorted(ROOT.glob("*.tf"))}
TF = FILES["lights-test-people.tf"]
ME = "cloudflare_zero_trust_access_policy.lights_test_people"


def block(text, kind, name):
    m = re.search(r'^resource "%s" "%s" \{\n(.*?)^\}' % (kind, name), text, re.M | re.S)
    assert m, (kind, name)
    return m.group(1)


class WhoGetsInTests(unittest.TestCase):
    def test_the_policy_names_eight_drawn_addresses_and_takes_the_mailed_code_alone(self):
        policy = block(TF, "cloudflare_zero_trust_access_policy", "lights_test_people")
        self.assertIn('decision         = "allow"', policy)
        self.assertIn("include          = [for address in local.lights_test_addresses : { email = { email = address } }]", policy)
        self.assertIn("require = [{ login_method = { id = cloudflare_zero_trust_access_identity_provider.onetimepin.id } }]", policy)
        # never a whole domain, a group or everybody
        self.assertNotRegex(TF, r"email_domain|email_list|everyone|\bgroup\b")
        people = re.search(r"lights_test_people = toset\(var\.lights_test_people_enabled \? \[(.*?)\] : \[\]\)", TF).group(1)
        self.assertEqual(len(set(re.findall(r'"(\d+)"', people))), 8)
        # the form that the inbox gives out (family-test-inbox/inbox.mjs, wasDrawn): 32 lowercase letters and digits
        person = block(TF, "random_password", "lights_test_person")
        for line in ("length   = 32", "upper    = false", "special  = false"):
            self.assertIn(line, person)

    def test_two_staging_applications_have_it_and_nothing_else_does(self):
        named = {name: text.count(ME) for name, text in FILES.items() if ME in text}
        self.assertEqual(named, {"lights-mcp-stage.tf": 1, "constellation-stage-smoke.tf": 1})
        for name, app, precedence in (("lights-mcp-stage.tf", "lights_mcp_stage_oidc", 2), ("constellation-stage-smoke.tf", "lights_stage_smoke", 7)):
            self.assertIn("[for p in %s : { id = p.id, precedence = %d }]" % (ME, precedence),
                          block(FILES[name], "cloudflare_zero_trust_access_application", app))
        # The addresses are in no other file either, so no other list can take them in.
        for name, text in FILES.items():
            if name != "lights-test-people.tf":
                self.assertNotRegex(text, r"lights_test_(addresses|person\b|mail\b)", name)
        self.assertNotIn("prod", TF.lower())


class TheirMailTests(unittest.TestCase):
    def test_it_is_behind_access_before_it_is_routed_for_the_agents_token_alone(self):
        app = block(TF, "cloudflare_zero_trust_access_application", "lights_test_inbox")
        self.assertEqual(re.findall(r"cloudflare_zero_trust_access_policy\.(\w+)", app), ["workers_stage_agents"])
        self.assertNotIn("bypass", TF)
        domain = block(TF, "cloudflare_workers_custom_domain", "lights_test_inbox")
        self.assertIn("cloudflare_zero_trust_access_application.lights_test_inbox,", domain)
        urls = block(TF, "cloudflare_workers_script_subdomain", "lights_test_inbox")
        self.assertRegex(urls, r"enabled\s+= false\n\s+previews_enabled = false")

    def test_the_worker_has_the_readable_host_alone_and_logs_no_request(self):
        worker = block(TF, "cloudflare_workers_script", "lights_test_inbox")
        self.assertIn("content_file       = local.family_stage_test_inbox.module", worker)
        self.assertEqual(set(re.findall(r"(?m)^      ([A-Z_]+)\s+=", worker)),
                         {"OPEN", "DOMAIN", "LOCAL_PART", "SENDER", "READ_HOST", "ACCESS_TEAM", "ACCESS_AUD"})
        self.assertIn("invocation_logs = false", worker)
        self.assertIn('sender = join("@", ["noreply", "notify.cloudflare.com"])', TF)
        # Access's, and the one of Lights' accounts on staging: no other, and never production's
        self.assertIn('accounts_sender = join("@", ["sign-in", local.lights_accounts_stage_mail.domain])', TF)
        self.assertIn('SENDER      = join(" ", [local.lights_test_mail.sender, local.lights_test_mail.accounts_sender])', worker)
        self.assertIn('domain = "lights-mail.dolphin-labs.dev"', FILES["lights-accounts-stage-mail.tf"])

    def test_the_accounts_service_gets_them_on_staging_alone(self):
        readers = {p.name for p in (ROOT / "scripts").iterdir()
                   if p.is_file() and "workers-stage-agents/lights-test-people" in p.read_text(errors="replace") and not p.name.startswith("test-")}
        self.assertEqual(readers, {"workers-stage-secrets.sh"})
        loader = (ROOT / "scripts/workers-stage-secrets.sh").read_text()
        self.assertEqual(loader.count("workers-stage-agents/lights-test-people --query"), 1)
        before = loader[: loader.index("workers-stage-agents/lights-test-people --query")]
        self.assertIn('if [[ "$SITE" == lights-accounts ]]; then', before[before.rindex("\nif [["):])

    def test_one_literal_address_is_routed_and_nothing_of_email_routing_itself_is_touched(self):
        rule = block(TF, "cloudflare_email_routing_rule", "lights_test_inbox")
        self.assertEqual(re.findall(r'type = "(\w+)"', rule), ["literal", "worker"])
        self.assertNotRegex(TF, r'resource "cloudflare_email_routing_(dns|settings|catch_all)"')
        others = [text for name, text in FILES.items() if name != "lights-test-people.tf"]
        self.assertFalse(any('"lights-test"' in text for text in others))

    def test_our_agents_read_the_addresses_as_they_read_the_token(self):
        secret = block(TF, "aws_secretsmanager_secret", "lights_test_people")
        self.assertIn('name        = "workers-stage-agents/lights-test-people"', secret)
        policy = block(TF, "aws_secretsmanager_secret_policy", "lights_test_people")
        self.assertIn("replace(aws_secretsmanager_secret_policy.stage_workers_agent_access.policy,", policy)
        self.assertNotIn('output "', TF)


class TakenBackTests(unittest.TestCase):
    def test_the_one_switch_takes_everything(self):
        found = re.findall(r'^resource "(\w+)" "(\w+)" \{\n(.*?)^\}', TF, re.M | re.S)
        self.assertEqual(len(found), 11)
        for kind, name, body in found:
            self.assertRegex(body, r"(?m)^  for_each\s+= local\.lights_test_(people|inbox)$", (kind, name))
            self.assertNotIn("prevent_destroy", body)
        self.assertIn('lights_test_inbox  = toset(var.lights_test_people_enabled ? ["stage"] : [])', TF)
        # The applications let go of the policy before it goes.
        self.assertIn("create_before_destroy = true", block(TF, "cloudflare_zero_trust_access_policy", "lights_test_people"))


if __name__ == "__main__":
    unittest.main(buffer=True)
