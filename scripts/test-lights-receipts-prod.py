#!/usr/bin/env python3
"""lights-receipts-prod.tf: receipts by email on the Lights production site. A parser, address and settings of its own,
shaped as staging's; each site's key invokes only its own function; the two addresses differ and each goes to its own
Worker; staging's are as they were; the settings reach production's container alone. Offline: reads the Terraform
source, calls nothing."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def code(text):
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


FILES = {path.name: code(path.read_text()) for path in sorted(ROOT.glob("*.tf"))}
EVERYTHING = "\n".join(FILES.values())
STAGE, PROD = FILES["lights-receipts.tf"], FILES["lights-receipts-prod.tf"]
LIGHTS_PROD, VISION = FILES["lights-prod.tf"], FILES["lights-vision.tf"]


def block(text, kind, name):
    m = re.search(r'^resource "%s" "%s" \{\n(.*?)^\}' % (re.escape(kind), re.escape(name)), text, re.M | re.S)
    assert m, (kind, name)
    return m.group(1)


def lines(body):
    """A block's lines with alignment, blank lines and the switch's count removed."""
    out = (" ".join(l.split()) for l in body.splitlines())
    return [l for l in out if l and l != "count = local.lights_prod_receipts_enabled ? 1 : 0"]


def as_stage(body):
    """A production block, with production's names turned back into staging's."""
    for prod, stage in (
        ("aws_iam_user.lights_vision_worker_prod.", "aws_iam_user.lights_vision_worker."),
        ("local.lights_prod_receipts_function", "local.lights_receipts.function"),
        ("lights_receipts_prod[0]", "lights_receipts"),
        (".lights_receipts_prod", ".lights_receipts"),
        ("lights-receipts-prod", "lights-receipts-stage"),
        ("lights-prod Worker", "lights-stage Worker"),
        ("by email, production:", "by email:"),
    ):
        body = body.replace(prod, stage)
    return body


SHAPED = (
    ("aws_cloudwatch_log_group", "lights_receipts", "lights_receipts_prod"),
    ("aws_iam_role", "lights_receipts", "lights_receipts_prod"),
    ("aws_iam_role_policy", "lights_receipts", "lights_receipts_prod"),
    ("aws_lambda_function", "lights_receipts", "lights_receipts_prod"),
    ("aws_lambda_function_url", "lights_receipts", "lights_receipts_prod"),
    ("aws_iam_user_policy", "lights_vision_worker_receipts", "lights_vision_worker_prod_receipts"),
    ("aws_cloudwatch_metric_alarm", "lights_receipts_invocations", "lights_receipts_prod_invocations"),
    ("aws_cloudwatch_metric_alarm", "lights_receipts_errors", "lights_receipts_prod_errors"),
)


WAITS = "  depends_on = [aws_iam_user_policy.lights_vision_worker_prod_receipts, cloudflare_email_routing_rule.lights_receipts_prod]\n"


class ShapeTests(unittest.TestCase):
    def test_each_production_block_is_stagings_but_for_the_names(self):
        for kind, stage, prod in SHAPED:
            with self.subTest(kind=kind, name=prod):
                body = block(PROD, kind, prod)
                # The alarms' own names are lights-receipts-<what>, with no site in staging's.
                body = body.replace('"lights-receipts-prod-invocations"', '"lights-receipts-invocations"')
                body = body.replace('"lights-receipts-prod-errors"', '"lights-receipts-errors"')
                # Production's URL alone waits (test_the_settings_go_only_to_productions_container).
                body = body.replace(WAITS, "")
                self.assertEqual(lines(as_stage(body)), lines(block(STAGE, kind, stage)))

    def test_every_resource_is_behind_its_switch_but_the_mail_backstop(self):
        found = re.findall(r'^resource "(\w+)" "(\w+)"', PROD, re.M)
        self.assertEqual(sorted(found), sorted(
            [(k, p) for k, _, p in SHAPED]
            + [("cloudflare_email_routing_rule", "lights_receipts_prod"), ("cloudflare_r2_bucket_lifecycle", "lights_receipts_prod")]))
        for kind, name in found:
            body = block(PROD, kind, name)
            if kind == "cloudflare_r2_bucket_lifecycle":
                self.assertNotRegex(body, r"(?m)^\s+count\s+=")
            else:
                switch = "route" if kind == "cloudflare_email_routing_rule" else "enabled"
                self.assertEqual(re.findall(r"(?m)^  count\s+= local\.(\w+) \? 1 : 0$", body), ["lights_prod_receipts_" + switch], (kind, name))
        self.assertIn('lights_prod_receipts_function   = "lights-receipts-prod"', PROD)

    def test_the_raw_mail_backstop_is_stagings_on_productions_private_bucket(self):
        prod = block(PROD, "cloudflare_r2_bucket_lifecycle", "lights_receipts_prod")
        stage = block(STAGE, "cloudflare_r2_bucket_lifecycle", "lights_receipts")
        self.assertIn('bucket_name = cloudflare_r2_bucket.lights_prod["lights-receipts-prod"].name', prod)
        self.assertEqual(prod[prod.index("rules = ["):], stage[stage.index("rules = ["):])
        self.assertIn("enabled     = false", block(LIGHTS_PROD, "cloudflare_r2_managed_domain", "lights_prod"))
        self.assertIn("prevent_destroy = true", block(LIGHTS_PROD, "cloudflare_r2_bucket", "lights_prod"))


class SwitchTests(unittest.TestCase):
    def test_the_parser_is_made_and_nothing_is_routed_yet(self):
        self.assertRegex(PROD, r"(?m)^  lights_prod_receipts_enabled = true$")
        self.assertRegex(PROD, r"(?m)^  lights_prod_receipts_routed  = false$")
        self.assertEqual(len(re.findall(r"(?m)^  lights_prod_receipts_(?:enabled|routed)\s*=", EVERYTHING)), 2)

    def test_the_rule_and_the_settings_need_both_switches(self):
        self.assertRegex(PROD, r"(?m)^  lights_prod_receipts_route = local\.lights_prod_receipts_enabled && local\.lights_prod_receipts_routed && ")
        # The second switch is read by the route and the precondition alone: nothing gets round the route.
        self.assertEqual(len(re.findall(r"local\.lights_prod_receipts_routed\b", EVERYTHING)), 2)
        self.assertIn("count    = local.lights_prod_receipts_route ? 1 : 0",
                      block(PROD, "cloudflare_email_routing_rule", "lights_receipts_prod"))
        # Off, the settings are an empty map, and production's container names none of them any other way.
        self.assertRegex(PROD, r"(?s)lights_prod_receipts_env = local\.lights_prod_receipts_route \? \{.*?\n  \} : \{\}\n")
        self.assertNotIn("LIGHTS_RECEIPTS_", LIGHTS_PROD)

    def test_routing_alone_is_refused_by_the_outputs_precondition(self):
        out = re.search(r'^output "lights_receipts_prod" \{\n(.*?)^\}', PROD, re.M | re.S).group(1)
        self.assertIn("precondition {", out)
        self.assertIn("condition     = local.lights_prod_receipts_enabled || !local.lights_prod_receipts_routed\n", out)


class KeyTests(unittest.TestCase):
    def test_each_sites_key_invokes_only_its_own_function(self):
        grants = {}
        for kind in ("aws_iam_user_policy", "aws_iam_role_policy"):
            for name, body in re.findall(r'^resource "%s" "(\w+)" \{\n(.*?)^\}' % kind, EVERYTHING, re.M | re.S):
                if "aws_lambda_function.lights_receipts" in body and "lambda:Invoke" in body:
                    user = re.search(r"user\s+= aws_iam_user\.(\w+)\.name", body).group(1)
                    grants[user] = sorted(set(re.findall(r"aws_lambda_function\.(\w+)(?:\[0\])?\.arn", body)))
        self.assertEqual(grants, {"lights_vision_worker": ["lights_receipts"],
                                  "lights_vision_worker_prod": ["lights_receipts_prod"]})
        self.assertNotRegex(EVERYTHING, r'resource "aws_lambda_permission" "lights_receipts')
        self.assertNotIn("cors", block(PROD, "aws_lambda_function_url", "lights_receipts_prod"))


class AddressTests(unittest.TestCase):
    def test_two_addresses_each_to_its_own_worker_and_no_catch_all(self):
        self.assertIn('lights_receipts_local_part = "receipts"\n', STAGE)
        self.assertIn('lights_prod_receipts_local_part = "lights-receipts"\n', PROD)
        self.assertIn("lights_prod_receipts_domain     = local.dolphin_labs_domain\n", PROD)
        rule = block(PROD, "cloudflare_email_routing_rule", "lights_receipts_prod")
        self.assertIn('matchers = [{ type = "literal", field = "to", value = "${local.lights_prod_receipts_local_part}@${local.lights_prod_receipts_domain}" }]', rule)
        self.assertIn('actions  = [{ type = "worker", value = [local.lights_prod_worker] }]', rule)
        self.assertIn('lights_prod_worker   = "lights-prod"', LIGHTS_PROD)
        self.assertIn("priority = 40", rule)
        self.assertNotIn("cloudflare_email_routing_catch_all", EVERYTHING)
        # No other rule on the zone takes the local part: the aliases are these, plus privacy@.
        email = FILES["dolphin-labs-email.tf"]
        aliases = re.search(r"dolphin_work_aliases = \{\n(.*?)\n    \} : k => v", email, re.S).group(1)
        self.assertEqual(re.findall(r"^\s+(\w+)\s+= ", aliases, re.M), ["ej", "feedback", "steve"])


class StagingTests(unittest.TestCase):
    def test_staging_keeps_its_address_worker_priority_and_settings(self):
        rule = block(STAGE, "cloudflare_email_routing_rule", "lights_receipts")
        self.assertIn("priority = 30", rule)
        self.assertIn("value = [local.lights_vision_worker.worker]", rule)
        self.assertIn('function    = "lights-receipts-stage"', STAGE)
        for text in (STAGE, VISION):
            self.assertNotRegex(text, r"lights_prod_receipts|lights_receipts_prod")
        self.assertNotRegex(PROD, r"moved \{|import \{")

    def test_the_settings_go_only_to_productions_container(self):
        env = re.search(r"lights_prod_receipts_env = local\.lights_prod_receipts_route \? \{\n(.*?)\n  \} : \{\}", PROD, re.S).group(1)
        self.assertEqual(re.findall(r"(LIGHTS_\w+)\s+= (\S+)", env), [
            ("LIGHTS_RECEIPTS_URL", "aws_lambda_function_url.lights_receipts_prod[0].function_url"),
            ("LIGHTS_RECEIPTS_REGION", "var.aws_region"),
            ("LIGHTS_RECEIPTS_DOMAIN", "local.lights_prod_receipts_domain"),
            ("LIGHTS_RECEIPTS_LOCAL_PART", "local.lights_prod_receipts_local_part"),
        ])
        # Defined once and read once, by production's merge.
        self.assertEqual(len(re.findall(r"local\.lights_prod_receipts_env\b", EVERYTHING)), 1)
        merge = re.search(r"lights_prod_worker_env = merge\((.*?)\n  \)", LIGHTS_PROD, re.S).group(1)
        self.assertIn("local.lights_prod_receipts_env,", merge)
        # The container waits, through the URL it names, for the key's grant and the mail rule.
        self.assertIn(WAITS, block(PROD, "aws_lambda_function_url", "lights_receipts_prod"))


class DeployTests(unittest.TestCase):
    def test_the_workflow_learns_productions_function_by_a_name_of_its_own(self):
        labs = FILES["dolphin-labs-lights.tf"]
        variable = block(labs, "github_actions_environment_variable", "dolphin_labs_lights_receipts_prod")
        self.assertIn('variable_name = "LIGHTS_RECEIPTS_FUNCTION_PROD"', variable)
        self.assertIn("value         = aws_lambda_function.lights_receipts_prod[0].function_name", variable)
        self.assertIn('environment   = github_repository_environment.dolphin_labs_lights["lights-receipts"].environment', variable)
        self.assertIn("depends_on = [aws_iam_role_policy.dolphin_labs_lights_receipts]", variable)
        three = block(labs, "github_actions_environment_variable", "dolphin_labs_lights_receipts")
        self.assertIn("LIGHTS_RECEIPTS_FUNCTION        = aws_lambda_function.lights_receipts.function_name", three)
        # constellation's own deploy role stays staging's.
        self.assertNotIn("lights_receipts_prod", block(STAGE, "aws_iam_role_policy", "lights_receipts_deploy"))


if __name__ == "__main__":
    unittest.main(buffer=True)
