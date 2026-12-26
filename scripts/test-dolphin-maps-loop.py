#!/usr/bin/env python3
"""dolphin-maps-loop.tf: dolphin-maps' scheduled loops in Lambda. The schedules start off and run in Los
Angeles time; the GitHub App's secret is readable by the function and the jumpbox role only; the deploy role
trusts one workflow on main; Terraform never takes the code back from the deploy; nobody but administration
deletes the journal. Offline."""
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "dolphin-maps-loop.tf").read_text()
AI = (ROOT / "dev-ai-services.tf").read_text()


def block(kind, name):
    m = re.search(r'^(?:resource|data|output|variable) (?:"%s" )?"%s" \{\n.*?^\}' % (kind, name), TF, re.S | re.M)
    assert m, "%s.%s missing" % (kind, name)
    return m.group()


class ScheduleTests(unittest.TestCase):
    def test_both_schedules_start_off_behind_one_committed_gate(self):
        self.assertRegex(block("", "dolphin_maps_loop_enabled"), r"default\s+= false")
        # The signals pass has a switch of its own (no GitHub Actions copy to cut over from), off too.
        self.assertRegex(block("", "dolphin_maps_signals_enabled"), r"default\s+= false")
        schedule = block("aws_scheduler_schedule", "dolphin_maps_loop")
        # The PeMS feed collector has its own switch too, off.
        self.assertRegex(block("", "dolphin_maps_pems_feed_enabled"), r"default\s+= false")
        self.assertIn('state      = (each.key == "signals" ? var.dolphin_maps_signals_enabled : each.key == "pems" ? var.dolphin_maps_pems_feed_enabled : each.key == "trivia" ? var.dolphin_maps_trivia_enabled : var.dolphin_maps_loop_enabled) ? "ENABLED" : "DISABLED"', schedule)
        self.assertIn('state      = var.dolphin_maps_loop_enabled ? "ENABLED" : "DISABLED"', block("aws_scheduler_schedule", "dolphin_maps_loop_extra"))

    def test_the_schedules_are_in_los_angeles_time_and_name_their_mode(self):
        schedule = block("aws_scheduler_schedule", "dolphin_maps_loop")
        self.assertIn('schedule_expression_timezone = "America/Los_Angeles"', schedule)
        self.assertIn("input    = jsonencode({ mode = each.key })", schedule)
        self.assertIn("schedule_expression          = each.value.schedule", schedule)
        self.assertIn("arn      = aws_lambda_function.dolphin_maps_loop[each.key].arn", schedule)
        self.assertIn('live  = { schedule = "cron(*/5 6-8 ? * MON-FRI *)", timeout = 300, memory = 1024 }', TF)
        self.assertIn('sweep = { schedule = "cron(0 23 ? * SUN *)", timeout = 900, memory = 2048 }', TF)
        # The refit is its own function with its own 15 minutes, an hour after the sweep (dolphin-maps #198).
        self.assertIn('refit = { schedule = "cron(0 0 ? * MON *)", timeout = 900, memory = 2048 }', TF)
        # Signals: nightly, with the memory the Bay Area's graph needs (about 2.5 GB at its peak on a dev box).
        self.assertIn('signals = { schedule = "cron(30 2 * * ? *)", timeout = 900, memory = 4096 }', TF)

    def test_a_failed_pass_is_not_retried(self):
        self.assertIn("maximum_retry_attempts       = 0", block("aws_lambda_function_event_invoke_config", "dolphin_maps_loop"))
        self.assertIn("for_each                     = aws_lambda_function.dolphin_maps_loop", block("aws_lambda_function_event_invoke_config", "dolphin_maps_loop"))
        self.assertIn("maximum_retry_attempts       = 0", block("aws_scheduler_schedule", "dolphin_maps_loop"))


class AccessTests(unittest.TestCase):
    def test_the_github_app_secret_is_the_function_and_the_jumpbox_role_only(self):
        policy = block("aws_secretsmanager_secret_policy", "dolphin_maps_loop_github_app")
        self.assertIn('Effect    = "Deny"', policy)
        self.assertIn("concat([aws_iam_role.dolphin_maps_loop.arn], local.github_admin_token_readers)", policy)
        self.assertNotIn("games_mp_admin_principals", policy)
        self.assertNotIn("secret_string", TF)

    def test_the_function_reads_its_secrets_and_writes_only_the_journal(self):
        policy = block("aws_iam_role_policy", "dolphin_maps_loop")
        self.assertIn("concat([aws_secretsmanager_secret.dolphin_maps_loop_github_app.arn, aws_secretsmanager_secret.browserbase.arn, aws_secretsmanager_secret.dolphin_maps_pems.arn, aws_secretsmanager_secret.balldontlie.arn, aws_secretsmanager_secret.dolphin_maps_drives_read.arn], [for s in aws_secretsmanager_secret.search_fetch_api_key : s.arn])", policy)
        self.assertIn('Resource = "${aws_s3_bucket.dolphin_maps_loop.arn}/journal/*"', policy)
        self.assertNotIn("code/", policy)
        self.assertIn("aws_iam_role.dolphin_maps_loop.arn", re.search(r"browserbase_readers = \[[^\]]*\]", AI).group())
        # The games pass: the Ball Don't Lie key's policy lets the loop's role read it, and the function is told its name.
        bdl = (ROOT / "dolphin-maps-balldontlie.tf").read_text()
        self.assertIn("concat(local.games_mp_admin_principals, [aws_iam_role.dev_server.arn, aws_iam_role.dolphin_maps_loop.arn])", bdl)
        self.assertIn('local.nextjs_ct_serving ? { StringNotEquals = { "aws:userid" = local.dolphin_maps_balldontlie_nextjs_sessions } } : {}', bdl)
        self.assertIn('local.family_apple_owner_session,', bdl)
        self.assertIn('"${aws_iam_role.nextjs_dev.unique_id}:ct-skevh",', bdl)
        # Only ejc3 and skevh on nextjs-ct read it and nothing more, through the secret's own policy.
        allow = re.search(r'Sid       = "ApprovedNextjsContainersReadIt".*?\n      \},', bdl, re.S).group()
        self.assertIn('Effect    = "Allow"', allow)
        self.assertIn("Principal = { AWS = aws_iam_role.nextjs_dev.arn }", allow)
        self.assertIn('Action    = ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"]', allow)
        self.assertIn("Resource  = aws_secretsmanager_secret.balldontlie.arn", allow)
        self.assertIn('Condition = { StringEquals = { "aws:userid" = local.dolphin_maps_balldontlie_nextjs_sessions } }', allow)
        self.assertIn("BALLDONTLIE_SECRET_ID = aws_secretsmanager_secret.balldontlie.name", block("aws_lambda_function", "dolphin_maps_loop"))

    def test_the_drives_credential_is_read_by_the_loop_and_administration_only(self):
        policy = block("aws_secretsmanager_secret_policy", "dolphin_maps_drives_read")
        self.assertIn('Effect    = "Deny"', policy)
        self.assertIn('Action    = "secretsmanager:GetSecretValue"', policy)
        self.assertIn("concat(local.games_mp_admin_principals, [aws_iam_role.dolphin_maps_loop.arn])", policy)
        self.assertNotIn("dev_server", policy)
        self.assertIn("DRIVES_SECRET_ID      = aws_secretsmanager_secret.dolphin_maps_drives_read.name", block("aws_lambda_function", "dolphin_maps_loop"))
        # Public repository: the owner is named by an account id inside the secret's value, never here.
        self.assertNotRegex(TF, r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[a-z]{2,}")
        self.assertNotIn("turso.io", TF)

    def test_the_deploy_role_trusts_deploy_loop_yml_on_main_and_nothing_else(self):
        role = block("aws_iam_role", "dolphin_maps_loop_deploy")
        self.assertIn('"token.actions.githubusercontent.com:sub"              = local.dolphin_maps_loop_sub', role)
        self.assertIn('"dolphin-labs-hq/dolphin-maps/.github/workflows/deploy-loop.yml@refs/heads/main"', role)
        self.assertIn('dolphin_maps_loop_sub    = "repo:dolphin-labs-hq@316189183/dolphin-maps@1409029367:ref:refs/heads/main"', TF)
        self.assertNotIn("StringLike", role)
        deploy = block("aws_iam_role_policy", "dolphin_maps_loop_deploy")
        self.assertIn("Resource = [for f in aws_lambda_function.dolphin_maps_loop : f.arn]", deploy)
        self.assertIn('"${aws_s3_bucket.dolphin_maps_loop.arn}/code/*"', deploy)
        self.assertNotRegex(deploy, r"iam:|PassRole|AddPermission")

    def test_terraform_leaves_the_deployed_code_alone_but_owns_the_handler(self):
        fn = block("aws_lambda_function", "dolphin_maps_loop")
        self.assertIn("ignore_changes = [filename, source_code_hash, s3_bucket, s3_key, s3_object_version]", fn)
        self.assertRegex(fn, r'handler\s+= "index.handler"')
        self.assertIn("reserved_concurrent_executions = 1", fn)
        self.assertRegex(block("archive_file", "dolphin_maps_loop_placeholder"), r'source_file\s+= "\$\{path\.module\}/dolphin\-maps\-loop/index\.mjs"')

    def test_the_deploy_role_cannot_change_the_functions_configuration(self):
        deploy = block("aws_iam_role_policy", "dolphin_maps_loop_deploy")
        actions = re.search(r"Action\s+= \[([^\]]*lambda:[^\]]*)\]", deploy).group(1)
        self.assertNotIn("UpdateFunctionConfiguration", actions)
        self.assertIn('"lambda:UpdateFunctionCode"', actions)

    def test_the_journal_is_versioned_so_an_overwrite_keeps_the_record(self):
        self.assertIn('status = "Enabled"', block("aws_s3_bucket_versioning", "dolphin_maps_loop"))
        lifecycle = block("aws_s3_bucket_lifecycle_configuration", "dolphin_maps_loop")
        self.assertIn("noncurrent_version_expiration", lifecycle)
        self.assertIn("depends_on = [aws_s3_bucket_versioning.dolphin_maps_loop]", lifecycle)

    def test_only_administration_deletes_the_journal(self):
        policy = block("aws_s3_bucket_policy", "dolphin_maps_loop")
        statement = re.search(r'Sid       = "JournalIsNotDeletedByHand".*?\}\s*\}', policy, re.S).group()
        self.assertIn('"${aws_s3_bucket.dolphin_maps_loop.arn}/journal/*"', statement)
        self.assertIn("local.games_mp_admin_principals", statement)


class PemsTests(unittest.TestCase):
    def test_the_metal_boxes_read_and_put_it_through_one_managed_policy(self):
        doc = block("aws_iam_policy_document", "dolphin_maps_pems_dev")
        expected = {
            "ReadThePemsLogin": ({"secretsmanager:GetSecretValue"}, "aws_secretsmanager_secret.dolphin_maps_pems.arn"),
            "PutThePemsLogin": ({"secretsmanager:PutSecretValue", "secretsmanager:DescribeSecret"},
                                "aws_secretsmanager_secret.dolphin_maps_pems.arn"),
            "ReadAndPutTheBallDontLieKey": ({"secretsmanager:GetSecretValue", "secretsmanager:PutSecretValue", "secretsmanager:DescribeSecret"},
                                            "aws_secretsmanager_secret.balldontlie.arn"),
            "PutTheDrivesReadToken": ({"secretsmanager:PutSecretValue", "secretsmanager:DescribeSecret"},
                                      "aws_secretsmanager_secret.dolphin_maps_drives_read.arn"),
            "ReadTheTilesUpload": ({"secretsmanager:GetSecretValue"}, "aws_secretsmanager_secret.dolphin_maps_tiles_upload.arn"),
            "PutTheMusicKitKey": ({"secretsmanager:PutSecretValue", "secretsmanager:DescribeSecret"},
                                 "aws_secretsmanager_secret.dolphin_maps_musickit.arn"),
            "PutTheAppleKey": ({"secretsmanager:PutSecretValue", "secretsmanager:DescribeSecret"},
                               "aws_secretsmanager_secret.dolphin_maps_apple_key.arn"),
        }
        actual = {}
        for statement in re.findall(r"  statement \{(.*?)\n  \}", doc, re.S):
            sid = re.search(r'sid\s+= "([^"]+)"', statement).group(1)
            self.assertNotIn(sid, actual)
            actions = re.search(r"actions\s+= \[([^\]]+)\]", statement).group(1)
            resource = re.search(r"resources\s+= \[([^\]]+)\]", statement).group(1)
            if sid == "ReadTheTilesUpload":
                self.assertRegex(statement, r'condition\s*\{\s*test\s*= "ArnEquals"\s*variable = "ec2:SourceInstanceARN"\s*'
                                            r'values\s*= \[local\.constellation_applier_instance_arn\]\s*\}')
            actual[sid] = (set(re.findall(r'"([^"]+)"', actions)), resource)
        # Sharing the policy must not turn the MusicKit or drives-token write grants into read grants, or broaden a resource.
        self.assertEqual(actual, expected)
        attach = block("aws_iam_role_policy_attachment", "dolphin_maps_pems_dev")
        self.assertIn("role       = aws_iam_role.dev_server.name", attach)
        # dev-server-role's inline policies are at IAM's size limit: nothing here may add one for this secret.
        for m in re.finditer(r'resource "aws_iam_role_policy" "(\w+)"', TF):
            inline = block("aws_iam_role_policy", m.group(1))
            if "aws_iam_role.dev_server." in inline:
                self.assertNotIn("dolphin_maps_pems", inline, m.group(1))

    def test_only_administration_the_metal_boxes_and_the_loop_read_it(self):
        policy = block("aws_secretsmanager_secret_policy", "dolphin_maps_pems")
        self.assertIn('Effect    = "Deny"', policy)
        self.assertIn("concat(local.games_mp_admin_principals, [aws_iam_role.dev_server.arn, aws_iam_role.nextjs_dev.arn, aws_iam_role.dolphin_maps_loop.arn])", policy)


class TriviaTests(unittest.TestCase):
    """dolphin-maps-trivia.tf: the trivia pass is off, and shares no secret with the other loops in either direction."""

    TRIVIA = (ROOT / "dolphin-maps-trivia.tf").read_text()

    def test_it_is_off_behind_its_own_switch(self):
        self.assertRegex(self.TRIVIA, r'variable "dolphin_maps_trivia_enabled" \{[^}]*default\s+= false')
        self.assertIn('trivia = { schedule = "cron(30 3 * * ? *)", timeout = 900, memory = 1024 }', TF)

    def test_its_role_reads_its_own_secret_only_and_no_other_role_reads_it(self):
        fn = block("aws_lambda_function", "dolphin_maps_loop")
        self.assertIn('role = each.key == "trivia" ? aws_iam_role.dolphin_maps_trivia.arn : aws_iam_role.dolphin_maps_loop.arn', fn)
        self.assertIn('if each.key != "trivia" || contains(["LOOP_JOURNAL_BUCKET", "LOOP_JOURNAL_PREFIX"], name)', fn)
        self.assertEqual(re.findall(r"aws_secretsmanager_secret\.(\w+)\.arn", self.TRIVIA.split('resource "aws_iam_role_policy"')[1].split("\nresource ")[0]),
                         ["dolphin_maps_trivia"])
        self.assertIn('concat(local.games_mp_admin_principals, [aws_iam_role.dolphin_maps_trivia.arn])', self.TRIVIA)
        self.assertNotIn("dolphin_maps_trivia", block("aws_iam_role_policy", "dolphin_maps_loop"))
        self.assertIn('"${aws_s3_bucket.dolphin_maps_loop.arn}/journal/trivia/*"', self.TRIVIA)

    def test_the_r2_token_reaches_the_tiles_bucket_only_and_an_apply_keeps_the_queue_token(self):
        self.assertIn("_default_${cloudflare_r2_bucket.dolphin_maps_tiles.name}", self.TRIVIA)
        self.assertEqual(self.TRIVIA.count("com.cloudflare.edge.r2.bucket."), 1)
        self.assertIn("ignore_changes = [secret_string]", self.TRIVIA)


class ReplayTests(unittest.TestCase):
    def test_the_metal_boxes_can_read_noncurrent_journal_versions(self):
        grant = block("aws_iam_role_policy", "dev_server_dolphin_maps_loop_journal")
        self.assertIn('["s3:GetObject", "s3:GetObjectVersion"]', grant)
        self.assertIn('["s3:ListBucket", "s3:ListBucketVersions"]', grant)
        self.assertNotRegex(grant, r"s3:Put|s3:Delete")


class AlarmTests(unittest.TestCase):
    def test_each_loop_is_its_own_function_so_lambda_counts_every_sweep_failure(self):
        # A timeout, running out of memory or a failed start logs nothing of the function's own: only Lambda's
        # Errors metric for the sweep's own function sees every failure, and one failed sweep alarms.
        fn = block("aws_lambda_function", "dolphin_maps_loop")
        self.assertIn("for_each      = local.dolphin_maps_loop_modes", fn)
        self.assertIn('function_name = "${local.dolphin_maps_loop_name}-${each.key}"', fn)
        sweep = block("aws_cloudwatch_metric_alarm", "dolphin_maps_loop_sweep_failed")
        self.assertIn('metric_name         = "Errors"', sweep)
        self.assertIn('dimensions          = { FunctionName = aws_lambda_function.dolphin_maps_loop["sweep"].function_name }', sweep)
        self.assertIn("evaluation_periods  = 1", sweep)
        self.assertNotIn("aws_cloudwatch_log_metric_filter", TF)
        signals = block("aws_cloudwatch_metric_alarm", "dolphin_maps_loop_signals_failed")
        self.assertIn('dimensions          = { FunctionName = aws_lambda_function.dolphin_maps_loop["signals"].function_name }', signals)
        self.assertIn("evaluation_periods  = 1", signals)
        refit = block("aws_cloudwatch_metric_alarm", "dolphin_maps_loop_refit_failed")
        self.assertIn('dimensions          = { FunctionName = aws_lambda_function.dolphin_maps_loop["refit"].function_name }', refit)
        self.assertIn("evaluation_periods  = 1", refit)
        live = block("aws_cloudwatch_metric_alarm", "dolphin_maps_loop_errors")
        self.assertIn('aws_lambda_function.dolphin_maps_loop["live"].function_name', live)
        self.assertIn("evaluation_periods  = 6", live)
        self.assertIn("datapoints_to_alarm = 3", live)

    def test_dropped_passes_alarm_for_each_loop(self):
        dropped = block("aws_cloudwatch_metric_alarm", "dolphin_maps_loop_dropped")
        self.assertIn("for_each            = local.dolphin_maps_loop_modes", dropped)
        self.assertIn('metric_name         = "AsyncEventsDropped"', dropped)

    def test_a_loop_that_stops_running_alarms_while_its_schedule_is_on(self):
        idle = block("aws_cloudwatch_metric_alarm", "dolphin_maps_loop_not_running")
        self.assertIn("merge(var.dolphin_maps_loop_enabled ? { live = 4, sweep = 7, refit = 7, games = 2 } : {}, var.dolphin_maps_signals_enabled ? { signals = 2 } : {}, var.dolphin_maps_pems_feed_enabled ? { pems = 1 } : {}, var.dolphin_maps_trivia_enabled ? { trivia = 2 } : {})", idle)
        self.assertIn('metric_name         = "Invocations"', idle)
        self.assertIn('treat_missing_data  = "breaching"', idle)
        self.assertIn("datapoints_to_alarm = each.value", idle)

    def test_the_pems_feed_is_kept_written_once_and_alarmed(self):
        self.assertIn('pems = { schedule = "cron(*/5 * * * ? *)", timeout = 240, memory = 512 }', TF)
        failed = block("aws_cloudwatch_metric_alarm", "dolphin_maps_loop_pems_failed")
        self.assertIn('FunctionName = aws_lambda_function.dolphin_maps_loop["pems"].function_name', failed)
        self.assertIn("datapoints_to_alarm = 3", failed)
        self.assertIn('Sid       = "PemsFeedIsNotDeletedByHand"', TF)
        self.assertIn('Resource = "${aws_s3_bucket.dolphin_maps_loop.arn}/pems-feed/*"', TF)
        self.assertIn('Condition = { StringLike = { "s3:prefix" = ["pems-feed/*"] } }', TF)

    def test_the_placeholder_only_throws(self):
        text = (ROOT / "dolphin-maps-loop" / "index.mjs").read_text()
        self.assertIn("export const handler", text)
        self.assertIn("throw new Error", text)
        json.dumps(text)


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
