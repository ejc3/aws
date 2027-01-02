#!/usr/bin/env python3
"""Offline checks for security-hub-automation.tf and default-security-groups.tf.

A Security Hub automation rule silences an alert, so it must stay as narrow as its evidence: this account only, Security
Hub control findings only (never a GuardDuty or Inspector finding), exact security-group ARNs for the open-SSH rule and
exactly the nextjs-ct session policies for IAM.1, and exactly the podcast workers' Name tags for Dolphin's EC2.9. Adding a new
suppression means changing EXPECTED_RULES (or the Dolphin set) here on purpose.
The default security groups must declare no rule at all: the provider then removes every rule from them."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AUTOMATION = ROOT / "security-hub-automation.tf"
DEFAULTS = ROOT / "default-security-groups.tf"
MODULE = ROOT / "modules/pbox-fallback-site/main.tf"
ACCOUNT = "data.aws_caller_identity.current.account_id"

STAGING = "data.aws_caller_identity.staging.account_id"
DOLPHIN = "data.aws_caller_identity.dolphin.account_id"
# Resource name => (provider, the for_each source, the security module it waits for, the one account it matches).
RESOURCES = {
    "by_design": (None, 'local.security_hub_rules_by_region["us-west-1"]', "module.security_main_us_west_1", ACCOUNT),
    "by_design_west2": ("aws.west2", 'local.security_hub_rules_by_region["us-west-2"]', "module.security_main_us_west_2", ACCOUNT),
    "by_design_dr": ("aws.dr", 'local.security_hub_rules_by_region["us-east-1"]', "module.security_main_us_east_1", ACCOUNT),
    # staging runs its own Security Hub (no administrator): its rules are created in it, matching only it
    "by_design_staging": ("aws.staging", "local.security_hub_staging_rules", "module.security_staging_us_west_1", STAGING),
    "by_design_staging_dr": ("aws.staging_dr", "local.security_hub_staging_rules", "module.security_staging_us_east_1", STAGING),
    # Dolphin's findings arrive here (its Security Hub administrator, us-west-1): created here, matching only Dolphin
    "by_design_dolphin": (None, "local.security_hub_dolphin_rules", "module.dolphin_security_us_west_1", DOLPHIN),
}
CALLERS = {"staging": "aws.staging", "dolphin": "aws.dolphin"}

# Every rule, its controls and its resource scope. Account-wide rules have ("", []).
IAM_PREFIX = '"arn:aws:iam::${%s}:policy/nextjs-ct-member-"' % ACCOUNT
EXPECTED_RULES = {
    "ec2-public-ipv4-by-design": (["EC2.9"], "", []),
    "guardduty-protection-plans-off-by-design": (["GuardDuty.%d" % n for n in range(5, 12)], "", []),
    "inspector-ecr-lambda-code-off-by-design": (["Inspector.2", "Inspector.3"], "", []),
    "config-custom-recorder-role-by-design": (["Config.1"], "", []),
    "public-ip-assignment-by-design": (["EC2.25", "ECS.2"], "", []),
    "nextjs-ct-session-policies-by-design": (["IAM.1"], "PREFIX", [IAM_PREFIX]),
    # The one public Lambda function: run-cloud-broker's URL, which authenticates every call itself.
    "run-cloud-broker-public-url-by-design": (["Lambda.1"], "EQUALS", ["aws_lambda_function.run_cloud_broker.arn"]),
}
# The one tag-scoped rule: Dolphin's podcast speech-to-text workers, whose instance ids change every Batch run.
WHISPER_RULE = "dolphin-podcast-whisper-public-ip-by-design"
WHISPER_TAGS = [("Name", "dolphin-labs-podcast-whisper-spot"), ("Name", "dolphin-labs-podcast-whisper-on-demand")]
SSH_RULE = "public-ssh-by-design"
SSH_GROUPS = {
    "us-west-1": [
        "[aws_security_group.nextjs_dev.arn]",
    ],
    "us-west-2": [],
    "us-east-1": [],
}
# The groups the open-SSH rule names, by file: nextjs-dev still opens tcp 22 and member containers' Eternal Terminal
# ports (2023-2025) for non-owner accounts; owner accounts (ejc3, ubuntu) are restricted in sshd_config and port 2022
# is tunnel-only.
SSH_GROUP_SOURCES = {
    "nextjs-dev.tf": "nextjs_dev",
}
# Groups that have already migrated off public SSH/ET to the Cloudflare tunnel or fleet-only CIDRs:
# none may carry 0.0.0.0/0 or ::/0 ingress, and none may stay suppressed in public-ssh-by-design.
TUNNEL_ONLY_SSH_GROUPS = {
    "firecracker-dev.tf": "firecracker_dev",
    "ohio-dev.tf": "firecracker_dev_ohio",
    "x86-dev.tf": "x86_dev",
    "jumpbox2.tf": "jumpbox_2",
    "ohio-pbox.tf": "ohio_pbox",
    "modules/pbox-fallback-site/main.tf": "this",
}
DEFAULT_GROUPS = {
    "main": (None, "local.vpc_id"),
    "west1_default": (None, "data.aws_vpc.west1_default.id"),
    "runner": (None, "aws_vpc.runner[0].id"),
    "pbox_fallback_us_west_1": (None, "module.pbox_fallback_us_west_1.vpc_id"),
    "west2_default": ("aws.west2", "data.aws_vpc.west2_default.id"),
    "pbox_fallback_us_west_2": ("aws.west2", "module.pbox_fallback_us_west_2.vpc_id"),
    "east1_default": ("aws.dr", "data.aws_vpc.east1_default.id"),
    "pbox_fallback_us_east_1": ("aws.dr", "module.pbox_fallback_us_east_1.vpc_id"),
    "staging_west1_default": ("aws.staging", "data.aws_vpc.staging_west1_default.id"),
    "staging_east1_default": ("aws.staging_dr", "data.aws_vpc.staging_east1_default.id"),
    "dolphin_west1_default": ("aws.dolphin", "data.aws_vpc.dolphin_west1_default.id"),
    "dolphin_build": ("aws.dolphin", "each.value"),
    "family_weekly_restore": ("aws.family_backup", "module.family_weekly_restore[0].vpc_id"),
    "family_restore_stage": ("aws.family", "each.value.restores.vpc"),
    "family_restore_prod": ("aws.family_backup", "each.value.restores.vpc"),
    "fcvm_moves": ("aws.fcvm_fleet", "aws_vpc.fcvm_moves[each.key].id"),
}


def tf_files():
    return sorted(p for p in ROOT.rglob("*.tf") if not {".terraform", ".claude"} & set(p.relative_to(ROOT).parts))


def strip_comments(text):
    return "\n".join(re.sub(r"\s#.*$", "", line) if not line.lstrip().startswith("#") else "" for line in text.splitlines())


def matching(text, start):
    """Index just past the bracket closing the one at text[start], skipping quoted strings."""
    pairs = {"{": "}", "[": "]", "(": ")"}
    stack, i, quoted = [], start, False
    while i < len(text):
        c = text[i]
        if quoted:
            if c == "\\":
                i += 1
            elif c == '"':
                quoted = False
        elif c == '"':
            quoted = True
        elif c in pairs:
            stack.append(pairs[c])
        elif c in "}])":
            if not stack or stack.pop() != c:
                raise ValueError("unbalanced at %d" % i)
            if not stack:
                return i + 1
        i += 1
    raise ValueError("unclosed bracket at %d" % start)


def blocks(text, header):
    """Bodies of every block whose header line matches the regex `header`."""
    out = []
    for m in re.finditer(header + r"\s*\{", text):
        end = matching(text, m.end() - 1)
        out.append((m, text[m.end():end - 1]))
    return out


def attr(body, name):
    m = re.search(r"(?m)^\s*%s\s*=\s*(.+)$" % re.escape(name), body)
    if not m:
        return None
    value = m.group(1).strip()
    if value[0] in "[{(":
        start = body.index(value[0], m.start(1))
        return body[start:matching(body, start)]
    return value


def local_value(text, name):
    m = re.search(r"(?m)^  %s\s*=\s*" % re.escape(name), text)
    if not m:
        raise AssertionError("local %s not found" % name)
    start = m.end()
    return text[start:matching(text, start)]


def items(listtext):
    """Top-level elements of a bracketed HCL list or call argument list."""
    inner, out, depth, cur, quoted = listtext[1:-1], [], 0, "", False
    i = 0
    while i < len(inner):
        c = inner[i]
        if quoted:
            cur += c
            if c == "\\":
                cur += inner[i + 1]
                i += 1
            elif c == '"':
                quoted = False
        elif c == '"':
            quoted, cur = True, cur + c
        elif c in "{[(":
            depth, cur = depth + 1, cur + c
        elif c in "}])":
            depth, cur = depth - 1, cur + c
        elif c == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += c
        i += 1
    if cur.strip():
        out.append(cur.strip())
    return out


def tag_fields(listtext):
    """[(key, value)] of a resource_tags list; each element must be exactly { key = "...", value = "..." }."""
    out = []
    for element in items(listtext):
        m = re.fullmatch(r'\{\s*key\s*=\s*"([^"]+)"\s*,\s*value\s*=\s*"([^"]+)"\s*\}', element)
        if not m:
            raise AssertionError("resource_tags element is not { key, value }: %s" % element)
        out.append((m.group(1), m.group(2)))
    return out


def rule_fields(objtext):
    body = objtext[1:-1]
    return {
        "name": attr(body, "name").strip('"'),
        "order": int(attr(body, "order")),
        "controls": [c.strip('"') for c in items(attr(body, "controls"))],
        "resource_comparison": attr(body, "resource_comparison").strip('"'),
        "resource_ids": items(attr(body, "resource_ids")) if attr(body, "resource_ids") else None,
        "resource_tags": tag_fields(attr(body, "resource_tags")) if attr(body, "resource_tags") else None,
        "note": attr(body, "note"),
        "description": attr(body, "description"),
    }


class SecurityHubAutomation(unittest.TestCase):
    def setUp(self):
        self.text = strip_comments(AUTOMATION.read_text())
        self.rules = [rule_fields(o) for o in items(local_value(self.text, "security_hub_rules"))]
        self.ssh = rule_fields(local_value(self.text, "security_hub_open_ssh_rule"))

    def resources(self):
        return {m.group(1): body for m, body in blocks(self.text, r'resource "aws_securityhub_automation_rule" "([^"]+)"')}

    def test_no_other_automation_rule_anywhere(self):
        for path in tf_files():
            if path == AUTOMATION:
                continue
            self.assertNotIn('"aws_securityhub_automation_rule"', path.read_text(), path)
        self.assertEqual(set(self.resources()), set(RESOURCES))

    def test_every_rule_requires_this_account_security_hub_product_and_active(self):
        for name, body in self.resources().items():
            criteria = blocks(body, r"(?m)^  criteria")
            self.assertEqual(len(criteria), 1, name)
            crit = criteria[0][1]
            fields = {m.group(1): b for m, b in blocks(crit, r"(?m)^    (?:dynamic \")?([a-z_]+)\"?")}
            self.assertEqual(fields.get("aws_account_id", "").split(), ["comparison", "=", '"EQUALS"', "value", "=", RESOURCES[name][3]], name)
            self.assertEqual(fields.get("product_name", "").split(), ["comparison", "=", '"EQUALS"', "value", "=", '"Security', 'Hub"'], name)
            self.assertEqual(fields.get("record_state", "").split(), ["comparison", "=", '"EQUALS"', "value", "=", '"ACTIVE"'], name)
            # Only these fields: nothing that could widen a rule or reach another product's findings.
            self.assertEqual(set(fields), {"aws_account_id", "product_name", "record_state", "compliance_security_control_id",
                                           "resource_id", "resource_tags"}, name)
            self.assertNotIn("NOT_EQUALS", crit, name)
            self.assertNotIn("CONTAINS", crit, name)
            self.assertIn("comparison = \"EQUALS\"\n        value      = compliance_security_control_id.value", re.sub(r"[ ]+\n", "\n", crit), name)
            self.assertIn("comparison = each.value.resource_comparison", crit, name)
            # tags: exact values only (no CONTAINS, no NOT_*), from the rule's own list, empty for every untagged rule
            self.assertEqual(fields["resource_tags"].split(),
                             ["for_each", "=", "each.value.resource_tags", "content", "{", "comparison", "=", '"EQUALS"',
                              "key", "=", "resource_tags.value.key", "value", "=", "resource_tags.value.value", "}"], name)
            self.assertIn('status = "SUPPRESSED"', body, name)

    def test_no_rule_can_match_guardduty_or_inspector_findings(self):
        """Control findings only: every rule's one product criterion is EQUALS "Security Hub", and nothing names another
        product (product_arn, company_name, generator, finding type) that could reach a GuardDuty or Inspector finding."""
        for name, body in self.resources().items():
            (_, crit), = blocks(body, r"(?m)^  criteria")
            products = blocks(crit, r"(?m)^    product_name")
            self.assertEqual(len(products), 1, name)
            self.assertEqual(attr(products[0][1], "value"), '"Security Hub"', name)
            self.assertEqual(attr(products[0][1], "comparison"), '"EQUALS"', name)
            for other in ("product_arn", "company_name", "generator_id", "type", "product_fields"):
                self.assertNotRegex(crit, r"(?m)^\s*(dynamic \")?%s\b" % other, name)
            self.assertNotRegex(crit, r"(?i)\"(amazon )?(guardduty|inspector)\"", name)

    def test_regions_providers_and_preconditions(self):
        for name, body in self.resources().items():
            provider, source, module, _ = RESOURCES[name]
            self.assertEqual(attr(body, "provider"), provider, name)
            self.assertIn(" in %s :" % source, attr(body, "for_each"), name)
            self.assertIn("if local.security_posture_enabled", attr(body, "for_each"), name)
            self.assertIn(module, attr(body, "depends_on"), name)
            self.assertIn("(each.value.resource_comparison == \"\") == (length(each.value.resource_ids) == 0)", body, name)

    def test_rules_are_exactly_the_reviewed_set(self):
        got = {r["name"]: (r["controls"], r["resource_comparison"], r["resource_ids"]) for r in self.rules}
        self.assertEqual(got, EXPECTED_RULES)
        # the main and open-SSH rules render as before: no tag criterion
        for r in self.rules + [self.ssh]:
            self.assertEqual(r["resource_tags"], [], r["name"])
        self.assertEqual((self.ssh["name"], self.ssh["controls"], self.ssh["resource_comparison"]), (SSH_RULE, ["EC2.18", "EC2.19"], "EQUALS"))
        self.assertIsNone(self.ssh["resource_ids"])  # filled per region from security_hub_open_ssh_groups

    def test_staging_rules_are_the_three_by_design_main_rules(self):
        src = local_value(self.text, "security_hub_staging_rules")
        names = re.findall(r'"([a-z0-9-]+-by-design)"', src)
        self.assertEqual(names, ["guardduty-protection-plans-off-by-design", "inspector-ecr-lambda-code-off-by-design",
                                 "config-custom-recorder-role-by-design"])
        self.assertTrue(src.startswith("[for r in local.security_hub_rules :"), src[:60])
        for n in names:
            self.assertEqual(EXPECTED_RULES[n][1:], ("", []), n)  # account-wide controls only; no resource-scoped rule

    def test_dolphin_rules_are_the_reviewed_set(self):
        rules = [rule_fields(o) for o in items(local_value(self.text, "security_hub_dolphin_rules"))]
        got = {r["name"]: (r["controls"], r["resource_comparison"], r["resource_ids"], r["resource_tags"], r["order"])
               for r in rules}
        self.assertEqual(got, {
            "dolphin-inspector-ecr-lambda-code-off-by-design": (["Inspector.2", "Inspector.3"], "", [], [], 8),
            "dolphin-redis-public-ip-by-design": (["ECS.2"], "EQUALS",
                                                  ['"arn:aws:ecs:us-west-1:${%s}:service/dolphin/redis"' % DOLPHIN,
                                                   '"arn:aws:ecs:us-west-1:${%s}:service/dolphin/redis-stage"' % DOLPHIN,
                                                   '"arn:aws:ecs:us-west-1:${%s}:service/dolphin/rundown-collector"' % DOLPHIN,
                                                   '"arn:aws:ecs:us-west-1:${%s}:service/dolphin/dolphin-costume-stage"' % DOLPHIN,
                                                   '"arn:aws:ecs:us-west-1:${%s}:service/dolphin/dolphin-landing"' % DOLPHIN,
                                                   '"arn:aws:ecs:us-west-1:${%s}:service/dolphin/dolphin-landing-shadow"' % DOLPHIN,
                                                   '"arn:aws:ecs:us-west-1:${%s}:service/dolphin/dolphin-ci-controller"' % DOLPHIN], [], 9),
            "dolphin-config-custom-recorder-role-by-design": (["Config.1"], "", [], [], 10),
            "dolphin-labs-webhook-public-url-by-design": (["Lambda.1"], "EQUALS",
                                                          ['"arn:aws:lambda:us-west-1:${%s}:function:dolphin-labs-webhook"' % DOLPHIN],
                                                          [], 13),
            "dolphin-ci-ingest-public-url-by-design": (["Lambda.1"], "EQUALS",
                                                       ['"arn:aws:lambda:us-west-1:${%s}:function:dolphin-ci-ingest"' % DOLPHIN],
                                                       [], 14),
            "dolphin-ci-evidence-public-url-by-design": (["Lambda.1"], "EQUALS",
                                                         ['"arn:aws:lambda:us-west-1:${%s}:function:dolphin-ci-evidence"' % DOLPHIN],
                                                         [], 15),
            "dolphin-ci-supervisor-status-public-url-by-design": (["Lambda.1"], "EQUALS",
                                                                  ['"arn:aws:lambda:us-west-1:${%s}:function:dolphin-ci-supervisor-status"' % DOLPHIN],
                                                                  [], 16),
            "dolphin-ci-shadow-public-url-by-design": (["Lambda.1"], "EQUALS",
                                                       ['"arn:aws:lambda:us-west-1:${%s}:function:dolphin-ci-shadow"' % DOLPHIN],
                                                       [], 17),
            WHISPER_RULE: (["EC2.9"], "", [], WHISPER_TAGS, 11),
        })
        # they share us-west-1 with the main rules: orders and names must not collide
        main = {r["order"] for r in self.rules} | {self.ssh["order"]}
        self.assertFalse(main & {r["order"] for r in rules})
        for r in rules:
            self.assertIn("security-hub-automation.tf", r["note"])
        for r in rules:
            self.assertLessEqual(len(r["note"]), 512, r["name"])
            self.assertLessEqual(len(r["description"]), 1024, r["name"])

    def test_whisper_rule_is_dolphin_ec2_9_by_exact_name_tags(self):
        """The one tag-scoped rule: only in the Dolphin rules (matched to the Dolphin account by by_design_dolphin), only
        EC2.9, and only instances whose Name is exactly one of the two compute environments' values."""
        dolphin = [rule_fields(o) for o in items(local_value(self.text, "security_hub_dolphin_rules"))]
        tagged = [r for r in dolphin + self.rules + [self.ssh] if r["resource_tags"]]
        self.assertEqual([r["name"] for r in tagged], [WHISPER_RULE])
        rule, = tagged
        self.assertEqual(rule["controls"], ["EC2.9"])
        self.assertEqual(rule["resource_tags"], WHISPER_TAGS)
        self.assertEqual({k for k, _ in rule["resource_tags"]}, {"Name"})
        self.assertTrue(all(v.startswith("dolphin-labs-podcast-whisper-") for _, v in rule["resource_tags"]))
        self.assertLessEqual(len(rule["resource_tags"]), 20)
        self.assertNotIn(WHISPER_RULE, local_value(self.text, "security_hub_rules_by_region"))
        self.assertNotIn(WHISPER_RULE, local_value(self.text, "security_hub_staging_rules"))
        (_, res), = blocks(self.text, r'resource "aws_securityhub_automation_rule" "by_design_dolphin"')
        self.assertIn(" in local.security_hub_dolphin_rules :", attr(res, "for_each"))

    def test_dolphin_config_1_rule_stands_on_the_recorder_alarm(self):
        """Dolphin has no security-forward-audit path, and a Config.1 rule also hides a stopped recorder: the rule is
        allowed only with the alarm in the Dolphin account that raises a stopped, deleted or changed recorder (#564)."""
        dolphin = strip_comments((ROOT / "dolphin-security.tf").read_text())
        (_, rule), = blocks(dolphin, r'resource "aws_cloudwatch_event_rule" "dolphin_config_recorder"')
        self.assertEqual(attr(rule, "provider"), "aws.dolphin")
        pattern = rule[rule.index("event_pattern"):]
        self.assertIn('source        = ["aws.config"]', pattern)
        self.assertIn('"AWS API Call via CloudTrail"', pattern)
        self.assertIn('eventSource = ["config.amazonaws.com"]', pattern)
        names = set(re.findall(r'"(\w+)"', attr(pattern, "eventName") or ""))
        self.assertLessEqual({"StopConfigurationRecorder", "DeleteConfigurationRecorder", "PutConfigurationRecorder",
                              "DeleteDeliveryChannel", "PutDeliveryChannel"}, names)
        self.assertNotIn("account", pattern)  # its own account's calls, whoever makes them
        self.assertNotIn("errorCode", pattern)  # denied attempts alert too
        (_, target), = blocks(dolphin, r'resource "aws_cloudwatch_event_target" "dolphin_config_recorder"')
        self.assertEqual(attr(target, "provider"), "aws.dolphin")
        self.assertEqual(attr(target, "rule"), "aws_cloudwatch_event_rule.dolphin_config_recorder.name")
        self.assertEqual(attr(target, "arn"), "data.aws_sns_topic.dolphin_notices.arn")
        # the topic lets EventBridge publish for exactly this rule, and keeps the default same-account statement
        (_, policy), = blocks(dolphin, r'resource "aws_sns_topic_policy" "dolphin_notices"')
        self.assertEqual(attr(policy, "provider"), "aws.dolphin")
        self.assertIn('Principal = { Service = "events.amazonaws.com" }', policy)
        self.assertIn('ArnEquals = { "aws:SourceArn" = aws_cloudwatch_event_rule.dolphin_config_recorder.arn }', policy)
        self.assertIn('"AWS:SourceOwner" = data.aws_caller_identity.dolphin.account_id', policy)
        self.assertIn("aws_sns_topic_policy.dolphin_notices", attr(target, "depends_on"))
        # a failed delivery alarms
        (_, alarm), = blocks(dolphin, r'resource "aws_cloudwatch_metric_alarm" "dolphin_config_recorder_delivery"')
        self.assertEqual(attr(alarm, "provider"), "aws.dolphin")
        self.assertIn('"FailedInvocations"', alarm)
        self.assertIn("aws_cloudwatch_event_rule.dolphin_config_recorder.name", alarm)
        self.assertIn("data.aws_sns_topic.dolphin_alerts.arn", attr(alarm, "alarm_actions"))
        # the topic is the owner-subscribed one, read in the Dolphin account; and the suppression waits for the alarm
        alerts = strip_comments((ROOT / "dolphin-alerts.tf").read_text())
        (_, topic), = blocks(alerts, r'data "aws_sns_topic" "dolphin_alerts"')
        self.assertEqual(attr(topic, "provider"), "aws.dolphin")
        self.assertEqual(attr(topic, "name"), '"dolphin-alerts"')
        automation = strip_comments(self.text)
        (_, suppression), = blocks(automation, r'resource "aws_securityhub_automation_rule" "by_design_dolphin"')
        for dep in ("aws_cloudwatch_event_target.dolphin_config_recorder",
                    "aws_cloudwatch_metric_alarm.dolphin_config_recorder_delivery"):
            self.assertIn(dep, attr(suppression, "depends_on"))

    def test_account_callers_go_through_the_account_providers(self):
        everything = "\n".join(strip_comments(p.read_text()) for p in tf_files())
        for name, provider in CALLERS.items():
            found = blocks(everything, r'data "aws_caller_identity" "%s"' % name)
            self.assertEqual(len(found), 1, name)
            self.assertEqual(attr(found[0][1], "provider"), provider, name)

    def test_iam_prefix_is_exactly_the_session_policies(self):
        rule = next(r for r in self.rules if r["controls"] == ["IAM.1"])
        self.assertEqual(rule["resource_ids"], [IAM_PREFIX])
        self.assertTrue(rule["resource_ids"][0].endswith(':policy/nextjs-ct-member-"'))
        prefixed = [r["name"] for r in self.rules if r["resource_comparison"] == "PREFIX"]
        self.assertEqual(prefixed, [rule["name"]])

    def test_ssh_rule_names_exact_group_arns(self):
        groups = local_value(self.text, "security_hub_open_ssh_groups")
        got = {}
        for m in re.finditer(r'"(us-[a-z]+-\d)"\s*=\s*', groups):
            start = m.end()
            value = groups[start:matching(groups, start)]
            if value == "[]":
                got[m.group(1)] = []
            else:
                got[m.group(1)] = items(value[len("concat"):]) if value.startswith("concat") else [value]
        self.assertEqual(got, SSH_GROUPS)
        for refs in got.values():
            for ref in refs:
                self.assertNotIn('"', ref)  # a reference to a group, never a literal, prefix or wildcard
                self.assertRegex(ref, r"\.(arn|security_group_arn)\]?$")
        self.assertIn("length(arns) > 0 ? [merge(local.security_hub_open_ssh_rule, { resource_ids = arns })] : []", self.text)
        self.assertIn('value = aws_security_group.this.arn', re.sub(r"\s+", " ", MODULE.read_text()))

    def test_ssh_groups_open_only_ssh_and_et_to_the_internet(self):
        for path, name in SSH_GROUP_SOURCES.items():
            text = strip_comments((ROOT / path).read_text())
            found = blocks(text, r'resource "aws_security_group" "%s"' % name)
            self.assertEqual(len(found), 1, path)
            for _, ingress in blocks(found[0][1], r"(?m)^\s*(?:dynamic \")?ingress\"?"):
                if "0.0.0.0/0" in ingress or "::/0" in ingress:
                    ports = (attr(ingress, "from_port"), attr(ingress, "to_port"), attr(ingress, "protocol"))
                    allowed = {("22", "22", '"tcp"')}
                    if path == "nextjs-dev.tf":  # Member containers' Eternal Terminal ports (2022 is tunnel-only for ejc3)
                        allowed.update({("2023", "2023", '"tcp"'), ("2024", "2024", '"tcp"'), ("2025", "2025", '"tcp"')})
                    self.assertIn(ports, allowed, (path, ingress))
            # A rule added from outside the resource would escape the check above: there must be none. Root groups are
            # referenced from root files, the module's group from the module's own files.
            scope = [f for f in tf_files() if ("modules" in f.relative_to(ROOT).parts) == path.startswith("modules/")]
            ref = re.compile(r"aws_security_group\.%s(\[\d+\])?\.id" % name)
            for other in scope:
                text = other.read_text()
                for kind in ("aws_security_group_rule", "aws_vpc_security_group_ingress_rule"):
                    for _, body in blocks(text, r'resource "%s" "[^"]+"' % kind):
                        self.assertIsNone(ref.search(body), (other, kind))

    def test_tunnel_only_groups_have_no_public_ingress(self):
        for path, name in TUNNEL_ONLY_SSH_GROUPS.items():
            text = strip_comments((ROOT / path).read_text())
            found = blocks(text, r'resource "aws_security_group" "%s"' % name)
            self.assertEqual(len(found), 1, path)
            for _, ingress in blocks(found[0][1], r"(?m)^\s*(?:dynamic \")?ingress\"?"):
                self.assertNotIn("0.0.0.0/0", ingress, (path, ingress))
                self.assertNotIn("::/0", ingress, (path, ingress))
                if name in ("jumpbox_2", "firecracker_dev"):
                    self.assertNotIn("nextjs_dev", ingress, (path, ingress))
                    self.assertNotIn("x86_dev", ingress, (path, ingress))
                    self.assertNotIn("firecracker", ingress, (path, ingress))
                    self.assertNotIn("fcvm_arm", ingress, (path, ingress))
            # Also check standalone ingress rule resources targeting this group (root vs module-scoped).
            if path.startswith("modules/"):
                mod_dir = (ROOT / path).parent
                scope = sorted(mod_dir.glob("*.tf"))
            else:
                scope = [f for f in tf_files() if "modules" not in f.relative_to(ROOT).parts]
            ref = re.compile(r"aws_security_group\.%s(\[\d+\])?\.id" % name)
            for other in scope:
                other_text = strip_comments(other.read_text())
                for kind in ("aws_security_group_rule", "aws_vpc_security_group_ingress_rule"):
                    for _, body in blocks(other_text, r'resource "%s" "[^"]+"' % kind):
                        if not ref.search(body):
                            continue
                        if kind == "aws_security_group_rule" and attr(body, "type") != '"ingress"':
                            continue
                        self.assertNotIn("0.0.0.0/0", body, (other, kind, name))
                        self.assertNotIn("::/0", body, (other, kind, name))
                        if name in ("jumpbox_2", "firecracker_dev"):
                            self.assertNotIn("nextjs_dev", body, (other, kind, name))
                            self.assertNotIn("x86_dev", body, (other, kind, name))
                            self.assertNotIn("firecracker_dev_ohio", body, (other, kind, name))
                            self.assertNotIn("fcvm_arm", body, (other, kind, name))

    def test_security_hub_limits(self):
        orders = [r["order"] for r in self.rules] + [self.ssh["order"]]
        self.assertEqual(len(orders), len(set(orders)))
        self.assertTrue(all(1 <= o <= 1000 for o in orders))
        names = [r["name"] for r in self.rules] + [self.ssh["name"]]
        self.assertEqual(len(names), len(set(names)))
        for r in self.rules + [self.ssh]:
            self.assertLessEqual(len(r["controls"]), 20, r["name"])
            self.assertLessEqual(len(r["resource_ids"] or []), 20, r["name"])
            self.assertLessEqual(len(r["note"]), 512, r["name"])
            self.assertLessEqual(len(r["description"]), 1024, r["name"])
            self.assertIn("security-hub-automation.tf", r["note"], r["name"])
        self.assertLessEqual(max(len(v) for v in SSH_GROUPS.values()), 20)

    def test_ssh_note_says_when_it_ends(self):
        self.assertIn("Cloudflare VPN replaces public SSH", self.ssh["description"])
        self.assertIn("Cloudflare VPN replaces public SSH", self.ssh["note"])

    def test_ec2_9_rule_moved_not_recreated(self):
        for old, new in (("public_ipv4_by_design", "by_design"), ("public_ipv4_by_design_west2", "by_design_west2"),
                         ("public_ipv4_by_design_dr", "by_design_dr")):
            self.assertRegex(self.text, r'moved \{\s*from = aws_securityhub_automation_rule\.%s\[0\]\s*to\s*= aws_securityhub_automation_rule\.%s\["ec2-public-ipv4-by-design"\]\s*\}' % (old, new))


class DefaultSecurityGroups(unittest.TestCase):
    def test_every_default_group_declares_no_rule(self):
        seen = {}
        for path in tf_files():
            text = strip_comments(path.read_text())
            for m, body in blocks(text, r'resource "aws_default_security_group" "([^"]+)"'):
                self.assertEqual(path, DEFAULTS, m.group(1))
                self.assertNotRegex(body, r"\b(ingress|egress)\b", m.group(1))
                seen[m.group(1)] = (attr(body, "provider"), attr(body, "vpc_id"))
            for kind in ("aws_security_group_rule", "aws_vpc_security_group_ingress_rule", "aws_vpc_security_group_egress_rule"):
                for _, body in blocks(text, r'resource "%s" "[^"]+"' % kind):
                    self.assertNotIn("aws_default_security_group", body, path)
        self.assertEqual(seen, DEFAULT_GROUPS)

    def test_module_exposes_vpc_id(self):
        self.assertIn("value       = aws_vpc.this.id", MODULE.read_text())


if __name__ == "__main__":
    unittest.main(buffer=True)
