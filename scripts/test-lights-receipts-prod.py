#!/usr/bin/env python3
"""lights-receipts-prod.tf: receipts by email on the Lights production site. A parser, address and settings of its own,
shaped as staging's; each site's key invokes only its own function; the two addresses differ and each goes to its own
Worker; staging's are as they were; the settings reach production's container alone. Offline: reads the Terraform
source, calls nothing."""
import hashlib
import re
import unittest
from fnmatch import fnmatchcase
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


class ShapeTests(unittest.TestCase):
    def test_each_production_block_is_stagings_but_for_the_names(self):
        for kind, stage, prod in SHAPED:
            with self.subTest(kind=kind, name=prod):
                body = block(PROD, kind, prod)
                # The alarms' own names are lights-receipts-<what>, with no site in staging's.
                body = body.replace('"lights-receipts-prod-invocations"', '"lights-receipts-invocations"')
                body = body.replace('"lights-receipts-prod-errors"', '"lights-receipts-errors"')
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


    def test_the_rule_is_refused_while_the_function_holds_the_stand_in(self):
        rule = block(PROD, "cloudflare_email_routing_rule", "lights_receipts_prod")
        self.assertIn("precondition {", rule)
        self.assertIn("condition     = aws_lambda_function.lights_receipts_prod[0].code_sha256 != data.archive_file.lights_receipts_placeholder.output_base64sha256\n", rule)
        # A function keeps the stand-in it was made with (ignore_changes) while the archive follows the file, so an
        # edited stand-in would let the old one through. A change here needs another guard first.
        self.assertEqual(hashlib.sha256((ROOT / "lights-receipts/index.mjs").read_bytes()).hexdigest(),
                         "96747a8e658c649465acf24b37f39b68be79567ae60a276a3782c283b948894e")


INVOKES = ("lambda:invokefunction", "lambda:invokefunctionurl", "lambda:invokeasync", "lambda:invokewithresponsestream")
# The one function each Lights user may invoke. A user not named here may invoke none.
OWN = {"lights_vision_worker": "lights_receipts", "lights_vision_worker_prod": "lights_receipts_prod"}


def closing(text, start):
    """The index of the bracket that closes the one at text[start]."""
    depth = 0
    for i in range(start, len(text)):
        depth += (text[i] in "([{") - (text[i] in ")]}")
        if depth == 0:
            return i
    raise AssertionError("unbalanced: " + text[start:start + 80])


def resources(kind, everything):
    for m in re.finditer(r'^resource "%s" "(\w+)" \{\n(.*?)^\}' % kind, everything, re.M | re.S):
        yield m.group(1), m.group(2)


def expression(text, start):
    """The expression at `start`: up to a newline or comma outside any bracket, or the bracket that ends its object."""
    depth = 0
    for i in range(start, len(text)):
        if depth == 0 and text[i] in "\n,)]}":
            return text[start:i].strip()
        depth += (text[i] in "([{") - (text[i] in ")]}")
    return text[start:].strip()


def value_of(body, key):
    """The expression `key` is set to at the top level of an object's body, or None."""
    depth = 0
    for m in re.finditer(r"[(\[{]|[)\]}]|(?<![\w.\"])%s[ \t]*=(?!=)[ \t]*" % key, body):
        if m.group(0) in "([{":
            depth += 1
        elif m.group(0) in ")]}":
            depth -= 1
        elif depth == 0:
            return expression(body, m.end())
    return None


def local_value(name, everything):
    m = re.search(r"(?m)^  %s\s*=\s*" % name, everything)
    assert m, ("local", name)
    return expression(everything, m.end())


def lights_users_of(body, everything):
    """Which Lights IAM users a policy resource is on, following `each.value.user` into its for_each local."""
    expr = value_of(body, "user")
    assert expr, ("no user", body)
    if "each." in expr:
        each = value_of(body, "for_each")
        assert each, ("each with no for_each", body)
        expr += each + "".join(local_value(name, everything) for name in re.findall(r"\blocal\.(\w+)", each))
    return {u for u in re.findall(r'aws_iam_user\.(\w+)|"(lights[\w-]*)"', expr) for u in u if u.startswith("lights")}


def statements_of(body, everything):
    """(actions, resources) of each statement of an inline policy, as expressions. Anything it cannot read fails."""
    policy = value_of(body, "policy")
    assert policy, ("no policy", body)
    doc = re.fullmatch(r"data\.aws_iam_policy_document\.(\w+)\.json", policy)
    out = []
    if doc:
        text = re.search(r'^data "aws_iam_policy_document" "%s" \{\n(.*?)^\}' % doc.group(1), everything, re.M | re.S).group(1)
        assert not re.search(r"not_actions|not_resources|_policy_documents|dynamic ", text), ("unread document", doc.group(1))
        for m in re.finditer(r"(?<![\w.])statement\s*\{", text):
            inner = text[m.end():closing(text, m.end() - 1)]
            out.append((value_of(inner, "actions"), value_of(inner, "resources")))
    else:
        assert policy.startswith("jsonencode("), ("unread policy", policy)
        listed = value_of(policy[policy.index("{") + 1:policy.rindex("}")], "Statement")
        assert listed, ("no Statement", policy)
        ref = re.fullmatch(r"local\.(\w+)", listed)
        listed = local_value(ref.group(1), everything) if ref else listed
        assert listed.startswith("["), ("unread statements", listed)
        i = 1
        while (i := listed.find("{", i)) >= 0:
            end = closing(listed, i)
            inner = listed[i + 1:end]
            assert not (value_of(inner, "NotAction") or value_of(inner, "NotResource")), ("negated", inner)
            out.append((value_of(inner, "Action"), value_of(inner, "Resource")))
            i = end + 1
    assert out, ("no statements", body)
    return out


def invoke_grants(everything):
    """user -> every resource expression a lambda:Invoke* action of any of their inline policies names."""
    grants = {}
    for name, body in resources("aws_iam_user_policy", everything):
        users = lights_users_of(body, everything)
        if not users:
            continue
        for actions, target in statements_of(body, everything):
            assert actions and re.fullmatch(r'\[?[\s,]*("[^"$]+"[\s,]*)+\]?', actions), (name, "unread actions", actions)
            if any(fnmatchcase(call, a.lower()) for a in re.findall(r'"([^"]+)"', actions) for call in INVOKES):
                for user in users:
                    grants.setdefault(user, []).append(target)
    return grants


def wrong_grants(everything):
    return sorted((user, target) for user, targets in invoke_grants(everything).items() for target in targets
                  if user not in OWN or not re.fullmatch(r"aws_lambda_function\.%s(\[0\])?\.arn" % OWN[user], target or ""))


class KeyTests(unittest.TestCase):
    def test_each_sites_key_invokes_only_its_own_function(self):
        self.assertEqual(wrong_grants(EVERYTHING), [])
        self.assertEqual({user: len(targets) for user, targets in invoke_grants(EVERYTHING).items()},
                         {user: 2 for user in OWN})

    def test_no_lights_user_gets_policies_any_other_way(self):
        # Inline policies are what the test above reads: an attachment or a group would get round it.
        for kind in ("aws_iam_user_policy_attachment", "aws_iam_policy_attachment",
                     "aws_iam_user_group_membership", "aws_iam_group_membership"):
            for name, body in resources(kind, EVERYTHING):
                self.assertNotRegex(body, r"aws_iam_user\.lights|\"lights-", (kind, name))
        self.assertNotRegex(EVERYTHING, r'resource "aws_lambda_permission" "lights_receipts')
        self.assertNotIn("cors", block(PROD, "aws_lambda_function_url", "lights_receipts_prod"))

    def test_the_reading_catches_a_wildcard_and_the_other_sites_function(self):
        def policy(user, action, target):
            return ('\nresource "aws_iam_user_policy" "extra" {\n  user   = aws_iam_user.%s.name\n  policy = jsonencode({\n'
                    '    Statement = [{ Effect = "Allow", Action = %s, Resource = %s }]\n  })\n}\n') % (user, action, target)

        stage, own = "aws_lambda_function.lights_receipts.arn", "aws_lambda_function.lights_receipts_prod[0].arn"
        for action, target in (('"lambda:InvokeFunctionUrl"', '"*"'), ('"lambda:*"', '"*"'), ('"*"', '"*"'),
                               ('["lambda:Invoke*"]', stage), ('"lambda:InvokeFunction"', "[%s, %s]" % (own, stage))):
            with self.subTest(action=action, target=target):
                self.assertTrue(wrong_grants(EVERYTHING + policy("lights_vision_worker_prod", action, target)))
        self.assertTrue(wrong_grants(EVERYTHING + policy("lights_gear_photos_worker", '"lambda:InvokeFunction"', own)))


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
        version = block(LIGHTS_PROD, "aws_secretsmanager_secret_version", "lights_prod")
        # The container waits for the key's grant and the mail rule by name: routing them changes nothing it refers to.
        waits = re.search(r"(?ms)^  depends_on = \[\n(.*?)^  \]", version).group(1)
        for need in ("aws_iam_user_policy.lights_vision_worker_prod_receipts", "cloudflare_email_routing_rule.lights_receipts_prod"):
            self.assertRegex(waits, r"(?m)^    %s,$" % re.escape(need))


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
