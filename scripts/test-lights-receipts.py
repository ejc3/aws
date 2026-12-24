#!/usr/bin/env python3
"""lights-receipts.tf: receipts by email. One literal Email Routing rule (no catch-all) to the Lights staging Worker; a
parser Lambda that can call only Haiku 5.5's InvokeModel; the Worker's key may invoke it through its AWS_IAM URL only;
the deploy role updates only its code, from one constellation workflow on main in a main-only environment; the raw-mail
bucket deletes what is 90 days old. Offline: reads the Terraform source, calls nothing."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "lights-receipts.tf").read_text()
VISION = (ROOT / "lights-vision.tf").read_text()
EVERYTHING = "\n".join(path.read_text() for path in sorted(ROOT.glob("*.tf")))


def block(text, kind, name):
    m = re.search(r'^resource "%s" "%s" \{\n(.*?)^\}' % (re.escape(kind), re.escape(name)), text, re.M | re.S)
    assert m, (kind, name)
    return m.group(1)


def actions(text):
    fields = re.findall(r'Action\s*=\s*(\[.*?\]|"[^"]+")', text, re.S)
    return sorted(re.findall(r'"([^"]+)"', " ".join(fields)))


class RoutingTests(unittest.TestCase):
    def test_one_literal_rule_to_the_lights_worker_and_no_catch_all(self):
        rule = block(TF, "cloudflare_email_routing_rule", "lights_receipts")
        self.assertIn('matchers = [{ type = "literal", field = "to", value = "${local.lights_receipts_local_part}@${local.lights_receipts_domain}" }]', rule)
        self.assertIn('actions  = [{ type = "worker", value = [local.lights_vision_worker.worker] }]', rule)
        self.assertIn('worker    = "lights-stage"', VISION)
        self.assertIn("priority = 30", rule)
        # A catch-all would hand every unknown address on the domain to one app.
        self.assertNotIn("cloudflare_email_routing_catch_all", EVERYTHING)

    def test_gated_on_the_zone_not_on_people(self):
        self.assertIn("lights_receipts_enabled = local.dolphin_enabled\n", TF)
        for kind, name in (("cloudflare_email_routing_rule", "lights_receipts"),
                           ("terraform_data", "lights_receipts_subaddressing")):
            self.assertIn("count = local.lights_receipts_enabled ? 1 : 0", re.sub(r"count\s+=", "count =", block(TF, kind, name)))

    def test_subaddressing_call_keeps_the_token_off_the_command_line_and_checks_the_result(self):
        call = block(TF, "terraform_data", "lights_receipts_subaddressing")
        self.assertIn("--query SecretString --output text | python3 -I -c", call)
        self.assertIn("token = sys.stdin.read().strip()", call)
        self.assertIn('call("PATCH", {"support_subaddress": True})', call)
        self.assertIn('call("GET")["result"].get("support_subaddress") is not True', call)
        self.assertNotRegex(call, r"curl|Bearer \$|echo .*token")

    def test_no_address_literal_in_the_file(self):
        self.assertNotRegex(TF, r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}")


class LambdaTests(unittest.TestCase):
    def test_role_invokes_haiku_5_5_only_and_writes_its_own_logs(self):
        policy = block(TF, "aws_iam_role_policy", "lights_receipts")
        self.assertEqual(actions(policy), ["bedrock:InvokeModel", "logs:CreateLogStream", "logs:PutLogEvents"])
        self.assertEqual(re.findall(r'"(arn:aws:bedrock:[^"]+)"', policy), [
            "arn:aws:bedrock:*:${data.aws_caller_identity.current.account_id}:inference-profile/${local.bedrock_haiku_profile}",
            "arn:aws:bedrock:*::foundation-model/${local.bedrock_haiku_model}",
        ])
        self.assertIn('Resource = "${aws_cloudwatch_log_group.lights_receipts.arn}:*"', policy)

    def test_function_shape_and_code_owned_by_the_deploy(self):
        fn = block(TF, "aws_lambda_function", "lights_receipts")
        for line in ('runtime                        = "nodejs22.x"', 'architectures                  = ["arm64"]',
                     "memory_size                    = 1024", "timeout                        = 60",
                     "reserved_concurrent_executions = 5", 'handler                        = "index.handler"',
                     "BEDROCK_REGION = local.bedrock_haiku_region", "BEDROCK_MODEL  = local.bedrock_haiku_profile",
                     "ignore_changes = [filename, source_code_hash, s3_bucket, s3_key, s3_object_version]",
                     "log_group  = aws_cloudwatch_log_group.lights_receipts.name"):
            self.assertIn(line, fn)
        self.assertIn("retention_in_days = 30", block(TF, "aws_cloudwatch_log_group", "lights_receipts"))
        self.assertIn('authorization_type = "AWS_IAM"', block(TF, "aws_lambda_function_url", "lights_receipts"))
        self.assertIn('throw new Error("lights-receipts: no code deployed yet")', (ROOT / "lights-receipts/index.mjs").read_text())

    def test_alarms_go_to_cost_alerts(self):
        for name, metric, threshold in (("lights_receipts_invocations", "Invocations", "200"),
                                        ("lights_receipts_errors", "Errors", "5")):
            alarm = block(TF, "aws_cloudwatch_metric_alarm", name)
            self.assertIn('metric_name         = "%s"' % metric, alarm)
            self.assertIn("period              = 3600", alarm)
            self.assertIn("threshold           = %s\n" % threshold, alarm)
            self.assertIn("alarm_actions       = [aws_sns_topic.cost_alerts.arn]", alarm)


class WorkerGrantTests(unittest.TestCase):
    def test_worker_key_invokes_this_function_through_its_iam_url_only(self):
        policy = block(TF, "aws_iam_user_policy", "lights_vision_worker_receipts")
        self.assertIn("user = aws_iam_user.lights_vision_worker.name", policy)
        self.assertEqual(actions(policy), ["lambda:InvokeFunction", "lambda:InvokeFunctionUrl"])
        self.assertEqual(policy.count("Resource  = aws_lambda_function.lights_receipts.arn"), 2)
        self.assertIn('Condition = { StringEquals = { "lambda:FunctionUrlAuthType" = "AWS_IAM" } }', policy)
        self.assertIn('Condition = { Bool = { "lambda:InvokedViaFunctionUrl" = "true" } }', policy)

    def test_container_gets_the_url_region_and_address_config(self):
        version = block(VISION, "aws_secretsmanager_secret_version", "lights_vision_worker")
        for key, value in (("LIGHTS_RECEIPTS_URL", "aws_lambda_function_url.lights_receipts.function_url"),
                           ("LIGHTS_RECEIPTS_REGION", "var.aws_region"),
                           ("LIGHTS_RECEIPTS_DOMAIN", "local.lights_receipts_domain"),
                           ("LIGHTS_RECEIPTS_LOCAL_PART", "local.lights_receipts_local_part")):
            self.assertRegex(version, r"%s\s+= %s\n" % (key, re.escape(value)))
        self.assertIn('startswith(local.lights_vision_worker.container, "workers-stage/")', version)


class DeployTests(unittest.TestCase):
    def test_trust_is_one_workflow_on_main_in_its_environment(self):
        trust = block(TF, "aws_iam_role", "lights_receipts_deploy")
        self.assertIn("aws_iam_openid_connect_provider.github.arn", trust)
        self.assertIn('"repo:ejc3@1694850/constellation@1427792887:environment:${local.lights_receipts.environment}"', trust)
        self.assertIn('"token.actions.githubusercontent.com:ref"              = "refs/heads/main"', trust)
        self.assertIn('workflow    = "ejc3/constellation/.github/workflows/lights-receipts.yml@refs/heads/main"', TF)
        self.assertNotRegex(trust, r"StringLike|ForAnyValue|Not(Equals|Like)")

    def test_deploy_updates_code_only(self):
        policy = block(TF, "aws_iam_role_policy", "lights_receipts_deploy")
        self.assertEqual(actions(policy), ["lambda:GetFunction", "lambda:GetFunctionConfiguration", "lambda:UpdateFunctionCode"])
        self.assertIn("Resource = aws_lambda_function.lights_receipts.arn", policy)

    def test_environment_is_main_only_and_holds_the_three_variables(self):
        env = block(TF, "github_repository_environment", "lights_receipts")
        self.assertIn("can_admins_bypass = false", env)
        self.assertIn("custom_branch_policies = true", env)
        self.assertIn('branch_pattern = "main"', block(TF, "github_repository_environment_deployment_policy", "lights_receipts_main"))
        variables = block(TF, "github_actions_environment_variable", "lights_receipts")
        self.assertEqual(sorted(re.findall(r"^\s+(LIGHTS_RECEIPTS_\w+)\s+=", variables, re.M)),
                         ["LIGHTS_RECEIPTS_DEPLOY_ROLE_ARN", "LIGHTS_RECEIPTS_FUNCTION", "LIGHTS_RECEIPTS_REGION"])


class BucketTests(unittest.TestCase):
    def test_private_kept_and_raw_mail_expires_after_90_days(self):
        bucket = block(TF, "cloudflare_r2_bucket", "lights_receipts")
        self.assertIn("prevent_destroy = true", bucket)
        self.assertIn('location      = "wnam"', bucket)
        self.assertIn("enabled     = false", block(TF, "cloudflare_r2_managed_domain", "lights_receipts"))
        # The Worker deletes mail once handled; a 90-day backstop bounds what it never handles (#1179 review).
        life = block(TF, "cloudflare_r2_bucket_lifecycle", "lights_receipts")
        self.assertIn("bucket_name = cloudflare_r2_bucket.lights_receipts.name", life)
        self.assertIn('conditions = { prefix = "" }', life)
        self.assertIn('condition = { type = "Age", max_age = 90 * 24 * 3600 }', life)
        self.assertNotIn("cloudflare_account_token", TF)


class ExposureTests(unittest.TestCase):
    def test_no_resource_policy_and_no_cors_on_the_function(self):
        # The Worker's IAM user is the only invoker; a later principal = "*" permission or CORS must fail CI.
        self.assertNotIn('resource "aws_lambda_permission" "lights_receipts', EVERYTHING)
        self.assertNotIn("cors", block(TF, "aws_lambda_function_url", "lights_receipts"))


class SubaddressingDriftTests(unittest.TestCase):
    def test_every_plan_reads_it_back_and_warns_when_off(self):
        read = re.search(r'^data "external" "lights_receipts_subaddressing" \{\n(.*?)^\}', TF, re.M | re.S).group(1)
        self.assertIn('program = ["python3", "-I", "${path.module}/scripts/cf-email-subaddressing.py"]', read)
        self.assertIn("depends_on = [terraform_data.lights_receipts_subaddressing]", read)
        check = re.search(r'^check "lights_receipts_subaddressing_on" \{\n(.*?)^\}', TF, re.M | re.S).group(1)
        self.assertIn('["true", "unreachable"]', check)
        self.assertIn("terraform apply -replace='terraform_data.lights_receipts_subaddressing[0]'", check)
        # The exception is named where it is used, and recorded in AGENTS.md.
        self.assertIn("An exception the owner approved (2026-11-30, ejc3/aws#1179)", TF)
        self.assertIn("lights-receipts.tf's Email Routing subaddressing", (ROOT / "AGENTS.md").read_text())

    def test_the_reader_is_read_only_and_keeps_the_token_off_argv(self):
        src = (ROOT / "scripts" / "cf-email-subaddressing.py").read_text()
        self.assertNotIn("PATCH", src)
        self.assertNotIn('method="', src)
        self.assertIn('"--query", "SecretString"', src)
        self.assertIn('json.dump({"support_subaddress": state}, sys.stdout)', src)


if __name__ == "__main__":
    unittest.main(buffer=True)
