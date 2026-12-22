#!/usr/bin/env python3
"""dolphin-maps-planner.tf: two Lambda functions in the Dolphin account that only their own Worker can ask. No URL, schedule or
event source; an execution role that writes its own log and nothing else; one IAM user a Worker with InvokeFunction on its own
environment's function, its key in its own environment's container; reserved concurrency as the cap on spend; cost and error
alarms; and a deploy role for dolphin-maps' main that replaces code and may ask staging only."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "dolphin-maps-planner.tf").read_text()
MODERATION = (ROOT / "dolphin-maps-moderation.tf").read_text()
NAMES = ["PLANNER_AWS_ACCESS_KEY_ID", "PLANNER_AWS_REGION", "PLANNER_AWS_SECRET_ACCESS_KEY", "PLANNER_FUNCTION"]


def code(text):
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


CODE = code(TF) + "\n"


def block(kind, name):
    m = re.search(r'^%s "%s" \{\n.*?^\}\n' % (re.escape(kind), re.escape(name)), CODE, re.M | re.S)
    assert m, (kind, name)
    return m.group()


def flat(text):
    return re.sub(r"[ \t]+", " ", text)


class FunctionTests(unittest.TestCase):
    def test_shape_and_the_cap_on_spend(self):
        fn = flat(block('resource "aws_lambda_function"', "dolphin_maps_planner"))
        for text in ('architectures = ["arm64"]', "memory_size = 2048", "timeout = 90", 'runtime = "provided.al2023"',
                     "reserved_concurrent_executions = each.value.concurrency"):
            self.assertIn(text, fn)
        self.assertIn('prod = { worker = "dolphin-maps-prod", concurrency = 4,', flat(TF))
        self.assertIn('stage = { worker = "dolphin-maps-stage", concurrency = 1,', flat(TF))

    def test_nothing_else_can_ask_it(self):
        for kind in ("aws_lambda_function_url", "aws_lambda_permission", "aws_lambda_event_source_mapping", "aws_lambda_alias",
                     "aws_scheduler_schedule", "aws_cloudwatch_event_rule", "aws_apigatewayv2_api"):
            self.assertNotIn(kind, CODE)

    def test_a_question_is_kept_nowhere(self):
        fn = block('resource "aws_lambda_function"', "dolphin_maps_planner")
        for word in ("tracing_config", "dead_letter_config", "environment", "file_system_config", "layers"):
            self.assertNotIn(word, fn)
        event = flat(block('resource "aws_lambda_function_event_invoke_config"', "dolphin_maps_planner"))
        self.assertIn("maximum_retry_attempts = 0", event)
        self.assertIn("maximum_event_age_in_seconds = 60", event)
        self.assertNotIn("destination_config", event)

    def test_its_role_writes_its_own_log_and_nothing_else(self):
        policy = flat(block('resource "aws_iam_role_policy"', "dolphin_maps_planner"))
        self.assertEqual(re.findall(r"Action = (.*)", policy), ['["logs:CreateLogStream", "logs:PutLogEvents"]'])
        self.assertIn('Resource = "${aws_cloudwatch_log_group.dolphin_maps_planner[each.key].arn}:*"', policy)
        self.assertNotIn("aws_iam_role_policy_attachment", CODE)

    def test_everything_is_in_the_dolphin_account(self):
        found = re.findall(r'^resource "(aws_\w+)" "(\w+)" \{\n(.*?)^\}', CODE, re.M | re.S)
        self.assertGreaterEqual(len(found), 12)
        for kind, name, body in found:
            self.assertRegex(body, r"(?m)^  provider\s+= aws\.dolphin$", "%s.%s" % (kind, name))
        self.assertNotRegex(TF, r"\b\d{12}\b")


class KeyTests(unittest.TestCase):
    def test_each_worker_may_ask_its_own_function_only(self):
        policy = flat(block('resource "aws_iam_user_policy"', "dolphin_maps_planner_worker"))
        self.assertEqual(re.findall(r"Action = (.*)", policy), ['"lambda:InvokeFunction"'])
        self.assertEqual(re.findall(r"Resource = (.*)", policy), ["aws_lambda_function.dolphin_maps_planner[each.key].arn"])
        self.assertIn("user = aws_iam_user.dolphin_maps_planner_worker[each.key].name", policy)
        self.assertEqual(CODE.count('resource "aws_iam_user_policy"'), 1)
        self.assertNotIn("aws_iam_user_policy_attachment", CODE)
        self.assertNotIn("aws_iam_user_group", CODE)

    def test_each_key_goes_only_to_its_own_environment(self):
        env = flat(re.search(r"dolphin_maps_planner_worker_env = \{.*?\n  \}\n", CODE, re.S).group())
        self.assertEqual(sorted(re.findall(r"(PLANNER_[A-Z_]+) =", env)), NAMES)
        self.assertEqual(set(re.findall(r"dolphin_maps_planner(?:_worker)?\[(.*?)\]", env)), {"env"})
        value = block_in(MODERATION, 'resource "aws_secretsmanager_secret_version"', "dolphin_maps_moderation_worker")
        self.assertIn("merge(local.dolphin_maps_planner_worker_env[each.key], {", value)
        self.assertEqual(MODERATION.count("dolphin_maps_planner_worker_env["), 1)
        everywhere = [p.name for p in ROOT.glob("*.tf") if "aws_iam_access_key.dolphin_maps_planner_worker" in code(p.read_text())]
        self.assertEqual(everywhere, ["dolphin-maps-planner.tf"])


def block_in(text, kind, name):
    return re.search(r'^%s "%s" \{\n.*?^\}\n' % (re.escape(kind), re.escape(name)), code(text) + "\n", re.M | re.S).group()


class AlarmTests(unittest.TestCase):
    def test_cost_and_errors_reach_dolphin_alerts(self):
        cost = flat(block('resource "aws_cloudwatch_metric_alarm"', "dolphin_maps_planner_cost"))
        for text in ('metric_name = "Duration"', 'statistic = "Sum"', "period = 3600", "threshold = each.value.alarm_minutes * 60000"):
            self.assertIn(text, cost)
        limits = re.findall(r'(prod|stage) = \{ worker = "[^"]+", concurrency = (\d+), alarm_minutes = (\d+) \}', flat(TF))
        self.assertEqual({env for env, _, _ in limits}, {"prod", "stage"})
        for env, concurrency, minutes in limits:
            with self.subTest(environment=env):
                self.assertGreater(int(minutes), 0)
                self.assertLess(int(minutes), 60 * int(concurrency))
        errors = flat(block('resource "aws_cloudwatch_metric_alarm"', "dolphin_maps_planner_errors"))
        self.assertIn('metric_name = "Errors"', errors)
        for alarm in (cost, errors):
            self.assertIn("for_each = local.dolphin_maps_planner", alarm)
            self.assertIn("alarm_actions = [data.aws_sns_topic.dolphin_alerts.arn]", alarm)


class DeployTests(unittest.TestCase):
    def test_only_the_planner_workflow_on_main(self):
        role = flat(block('resource "aws_iam_role"', "dolphin_maps_planner_deploy"))
        self.assertIn("StringEquals", role)
        self.assertNotIn("StringLike", role)
        self.assertIn('"token.actions.githubusercontent.com:sub" = local.dolphin_maps_loop_sub', role)
        self.assertIn("dolphin-labs-hq/dolphin-maps/.github/workflows/deploy-planner.yml@refs/heads/main", role)
        self.assertNotIn('resource "aws_iam_openid_connect_provider"', CODE)

    def test_it_replaces_code_and_asks_staging_only(self):
        policy = flat(block('resource "aws_iam_role_policy"', "dolphin_maps_planner_deploy"))
        self.assertEqual(sorted(set(re.findall(r'"(lambda:\w+)"', policy))),
                         ["lambda:GetFunction", "lambda:GetFunctionConfiguration", "lambda:InvokeFunction", "lambda:UpdateFunctionCode"])
        ask = policy[policy.index('Sid = "AskStaging"'):]
        self.assertIn('Resource = aws_lambda_function.dolphin_maps_planner["stage"].arn', ask)
        self.assertNotIn('["prod"]', policy)


class DocsTests(unittest.TestCase):
    def test_agents_md_has_the_section(self):
        agents = (ROOT / "AGENTS.md").read_text()
        section = agents[agents.index("### Dolphin Maps' planner"):]
        section = section[:section.index("\n### ", 4)]
        for text in ("dolphin-maps-planner.tf", "dolphin-maps-planner-prod", "dolphin-maps-planner-stage", "-replace=", *NAMES):
            self.assertIn(text, section)


if __name__ == "__main__":
    unittest.main(buffer=True)
