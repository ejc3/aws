"""scripts/family-waiting.py and family-outside-waiting.tf: a case that waits for a person is told every day, and what can't be read never counts as none.

Offline: python3 -S -B scripts/test-family-waiting.py. With FAMILY_TEST_TERRAFORM and FAMILY_TEST_PLUGINS (terraform, and a folder with the providers) it also plans
the switched-on configuration with made-up providers.
"""
import contextlib
import datetime
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("waiting", ROOT / "scripts/family-waiting.py")
waiting = importlib.util.module_from_spec(spec)
spec.loader.exec_module(waiting)
TF = (ROOT / "family-outside-waiting.tf").read_text()
IDENTITY = (ROOT / "family-outside-identity.tf").read_text()
UTC = datetime.timezone.utc
DAILY = datetime.datetime(2027, 1, 30, 16, 5, tzinfo=UTC)
OTHER_HOUR = DAILY.replace(hour=3)
SITE = {"name": "staging", "numbers": True, "role": "example-role", "alarms": ["x-not-answering", "x-case-waits"]}
WELL = {"EndingWaiting": 0, "EndingRunSeconds": 60, "EndingBroken": 0, "MailsNoContact": 0}


class Watch:
    """CloudWatch as far as it is used. values: number -> value, or (value, minutes ago)."""

    def __init__(self, values=(), states=None, fails=False, code="Complete"):
        self.values, self.states, self.fails, self.code = dict(values), states or {}, fails, code

    def get_metric_data(self, MetricDataQueries, StartTime, EndTime, ScanBy, NextToken=None):
        if self.fails:
            raise RuntimeError("AccessDenied example-secret")
        assert EndTime - StartTime == datetime.timedelta(hours=2)
        if NextToken is None:  # the answers come on the second page
            return {"MetricDataResults": [], "NextToken": "2"}
        found = []
        for one in MetricDataQueries:
            metric = one["MetricStat"]["Metric"]
            assert metric["Namespace"] == "Family/Copies" and "Dimensions" not in metric
            given = self.values.get(metric["MetricName"])
            value, ago = given if isinstance(given, tuple) else (given, 1)
            at = [] if given is None else [EndTime - datetime.timedelta(minutes=ago)]
            found.append({"Id": one["Id"], "StatusCode": self.code, "Timestamps": at + [t - datetime.timedelta(minutes=1) for t in at], "Values": [value, 99][:2 * len(at)]})
        return {"MetricDataResults": found}

    def describe_alarms(self, AlarmNames, AlarmTypes, NextToken=None):
        if self.fails:
            raise RuntimeError("AccessDenied")
        assert AlarmTypes == ["MetricAlarm", "CompositeAlarm"]  # without it, CloudWatch leaves the composite ones out
        if NextToken is None:
            return {"CompositeAlarms": [{"AlarmName": n, "StateValue": self.states.get(n, "OK")} for n in AlarmNames if "answering" in n], "NextToken": "2"}
        return {"MetricAlarms": [{"AlarmName": n, "StateValue": self.states.get(n, "OK")} for n in AlarmNames if "answering" not in n and self.states.get(n) != "gone"]}


def run(values=None, now=DAILY, states=None, event=None, there=None, here=None, sites=(SITE,)):
    """What is sent, and whether the run was a clean one."""
    sent, out = [], io.StringIO()
    there = there or Watch(WELL if values is None else values)
    with contextlib.redirect_stdout(out):
        try:
            waiting.run(event, list(sites), 16, now, here or Watch(states=states), lambda site: there, lambda *what: sent.append(what))
            clean = True
        except RuntimeError:
            clean = False
    run.log = out.getvalue()
    return sent, clean


class WaitingTests(unittest.TestCase):
    def test_all_well_sends_nothing(self):
        for now in (DAILY, OTHER_HOUR):
            self.assertEqual(run(now=now), ([], True))

    def test_a_case_is_told_every_day_with_how_many_and_the_day(self):
        for left, words in ((4, "Somebody has to decide by 3 February 2027 (UTC), for the most urgent one."), (0, "Somebody has to decide today, on 30 January 2027 (UTC)"),
                            (-2, "The day by which somebody had to decide was 28 January 2027: please look now."), (None, "By which day isn't known, so please look today.")):
            with self.subTest(left=left):
                values = {**WELL, "EndingWaiting": 2, **({} if left is None else {"EndingDecideDays": left})}
                for day in (DAILY, DAILY.replace(hour=16, minute=6)):  # each day again, with nothing remembered
                    ((subject, message),), clean = run(values, now=day)
                    self.assertTrue(clean)
                    self.assertEqual(subject, "Family staging: something needs a person")
                    self.assertIn("2 cases wait for a person. " + words, message)
                    self.assertIn("This comes every day until it's settled.", message)
                self.assertEqual(run(values, now=OTHER_HOUR)[0], [])
        self.assertIn("1 case waits for a person.", run({**WELL, "EndingWaiting": 1})[0][0][1])

    def test_the_day_is_counted_from_when_the_number_was_sent(self):
        late = datetime.datetime(2027, 1, 31, 0, 5, tzinfo=UTC)
        found = {"EndingDecideDays": (late - datetime.timedelta(minutes=10), 1)}  # sent on the 30th, one day left
        self.assertIn("by 31 January 2027", waiting.by_when(found))

    def test_a_missing_number_is_never_none(self):
        for gone, words in (("EndingWaiting", "How many cases wait for a person isn't known"), ("EndingRunSeconds", "still runs isn't known")):
            with self.subTest(gone=gone):
                values = {k: v for k, v in WELL.items() if k != gone}
                self.assertIn(words, run(values)[0][0][1])
                self.assertEqual(run(values, now=OTHER_HOUR)[0], [], "told already, and every day")
                # within the hour in which it stopped, at any time of day, and once
                self.assertIn(words, run({**values, gone: (0, 40)}, now=OTHER_HOUR)[0][0][1])
                self.assertEqual(run({**values, gone: (0, 100)}, now=OTHER_HOUR)[0], [])
        self.assertIn("isn't known", run({})[0][0][1])

    def test_a_day_that_is_old_is_not_told(self):
        said = run({**WELL, "EndingWaiting": 1, "EndingDecideDays": (3, 50)})[0][0][1]
        self.assertIn("By which day isn't known", said)

    def test_what_else_calls_for_a_person(self):
        for name, value, words in (("EndingBroken", 1, "wasn't deleted in time"), ("MailsNoContact", 1, "Mails are being held back"), ("EndingUnreachedGone", 2, "nobody had decided"),
                                   ("EndingRunSeconds", 24 * 3600 + 1, "hasn't run to its end")):
            self.assertIn(words, run({**WELL, name: value})[0][0][1], name)
        self.assertEqual(run({**WELL, "EndingRunSeconds": 24 * 3600})[0], [])

    def test_alarms_that_are_on_or_gone(self):
        self.assertIn("Still on: x-not-answering, x-case-waits.", run(states={"x-not-answering": "ALARM", "x-case-waits": "ALARM"})[0][0][1])
        for state in ("INSUFFICIENT_DATA", "gone"):
            self.assertIn("Can't be told: x-case-waits.", run(states={"x-case-waits": state})[0][0][1])

    def test_what_cannot_be_read_is_said_and_is_no_clean_run(self):
        for how in ({"there": Watch(fails=True)}, {"there": Watch(WELL, code="InternalError")}):
            sent, clean = run(**how)
            self.assertFalse(clean)
            self.assertIn("The directory's numbers can't be read, so whether a case waits for a person isn't known.", sent[0][1])
            self.assertNotIn("example-secret", sent[0][1] + run.log)
        sent, clean = run(here=Watch(fails=True))
        self.assertFalse(clean)
        self.assertIn("Which alarms are on can't be read.", sent[0][1])
        self.assertEqual(run(here=Watch(fails=True), now=OTHER_HOUR), ([], False))
        # one environment that can't be read doesn't hide the other
        sent, clean = run(here=Watch(fails=True), sites=(SITE, {**SITE, "name": "production"}))
        self.assertEqual([subject for subject, _ in sent], [f"Family {name}: something needs a person" for name in ("staging", "production")])

    def test_without_the_numbers_it_goes_by_the_alarms(self):
        site = {**SITE, "numbers": False, "role": None}
        self.assertEqual(run(sites=(site,), there=Watch(fails=True)), ([], True))
        self.assertIn("Still on: x-case-waits.", run(sites=(site,), states={"x-case-waits": "ALARM"})[0][0][1])

    def test_a_test_message_is_marked_and_says_what_is_there(self):
        ((subject, message),), _ = run(event={"test": True}, now=OTHER_HOUR)
        self.assertEqual(subject, "TEST: Family staging: nothing needs a person")
        self.assertIn("This is a test of the daily message.", message)
        self.assertIn("Nothing waits for a person.", message)
        self.assertIn("2 cases wait", run({**WELL, "EndingWaiting": 2}, event={"test": True}, now=OTHER_HOUR)[0][0][1])
        for event in ({"test": "true"}, None, []):
            self.assertEqual(run(event=event)[0], [])

    def test_everything_is_off_and_hangs_on_a_switch(self):
        self.assertEqual(re.findall(r"^\s+enabled\s+= (\w+)", IDENTITY, re.M), ["false", "false"])
        self.assertEqual(re.findall(r"^    (?:stage|prod)\s+= (\w+)", TF.split("family_waiting_sites", 1)[0], re.M), ["false", "false"])
        for name, text in (("waiting", TF), ("identity", IDENTITY)):
            for block in re.findall(r'^resource "[^"]+" "[^"]+" \{\n.*?^\}', text, re.M | re.S):
                self.assertRegex(block, r"\n  (count|for_each)\s+= (local\.family_|\{ for pair in setproduct\(keys\(local\.family_outside_identity_on\))", name)

    def test_the_hour_and_the_role(self):
        self.assertIn('schedule_expression = "cron(5 * * * ? *)"', TF)
        self.assertIn('DAILY_AT = "16"', TF)
        self.assertEqual(re.findall(r'Action\s+= "(cloudwatch:\w+)"', TF), ["cloudwatch:GetMetricData", "cloudwatch:DescribeAlarms"])

    @unittest.skipUnless(os.environ.get("FAMILY_TEST_TERRAFORM"), "a plan with made-up providers")
    def test_switched_on_with_made_up_providers(self):
        with tempfile.TemporaryDirectory(prefix="family-waiting-") as folder:
            root = Path(folder)
            (root / "scripts").mkdir()
            for name in ("family-outside.py", "family-waiting.py"):
                (root / "scripts" / name).write_text((ROOT / "scripts" / name).read_text())
            on = IDENTITY.replace("enabled          = false", "enabled          = true").replace("waits_live       = false", "waits_live       = true").replace("host             = null", 'host             = "example.invalid"')
            (root / "identity.tf").write_text(on)
            stage, prod = TF.index("    stage = false"), TF.index("    prod  = false")
            self.assertLess(stage, prod)
            (root / "waiting.tf").write_text(TF.replace("    stage = false", "    stage = true").replace("    prod  = false", "    prod  = true"))
            (root / "around.tf").write_text(AROUND)
            (root / "account").mkdir()
            (root / "account" / "main.tf").write_text('output "account_id" {\n  value = "111122223333"\n}\n')
            (root / "on.tftest.hcl").write_text(CHECKS)
            env = {**os.environ, "CHECKPOINT_DISABLE": "1", "TF_IN_AUTOMATION": "1"}
            for command in (["init", "-backend=false", "-input=false", f"-plugin-dir={os.environ['FAMILY_TEST_PLUGINS']}"], ["test", "-no-color"]):
                done = subprocess.run([os.environ["FAMILY_TEST_TERRAFORM"], *command], cwd=root, env=env, capture_output=True, text=True, timeout=300)
                self.assertEqual(done.returncode, 0, done.stdout[-3000:] + done.stderr[-3000:])


# What the two files take from the rest of the repository.
AROUND = '''
terraform {
  required_providers {
    aws        = { source = "hashicorp/aws", configuration_aliases = [aws.family, aws.family_backup] }
    cloudflare = { source = "ejc3/cloudflare" }
    archive    = { source = "hashicorp/archive" }
  }
}
variable "aws_region" { default = "us-west-1" }
variable "cloudflare_account_id" { default = "example" }
locals {
  family_identity_stage_hostname = "stage.example.invalid"
  family_outside_networks        = toset(["IPv4", "IPv6"])
  family_outside_asks            = jsonencode([])
}
resource "aws_sns_topic" "cost_alerts" { name = "cost-alerts" }
resource "aws_iam_role" "family_outside" {
  name               = "family-outside"
  assume_role_policy = "{}"
}
module "family_account" { source = "./account" }
module "family_backup_account" { source = "./account" }
output "asks" {
  value     = local.family_outside_asks_here
  sensitive = true
}
'''
CHECKS = '''
mock_provider "aws" {}
mock_provider "aws" { alias = "family" }
mock_provider "aws" { alias = "family_backup" }
mock_provider "cloudflare" {}
run "on" {
  command = plan
  assert {
    condition     = length(aws_cloudwatch_metric_alarm.family_outside_identity) + length(aws_cloudwatch_metric_alarm.family_outside_identity_words) + length(aws_cloudwatch_metric_alarm.family_outside_identity_certificate) == 18
    error_message = "nine alarms for each environment, as the cost says"
  }
  assert {
    condition     = aws_cloudwatch_composite_alarm.family_outside_identity["stage"].alarm_rule == "ALARM(\\"family-identity-staging-ipv4-silent\\") OR ALARM(\\"family-identity-staging-ipv6-silent\\")"
    error_message = "one message over both networks, of that environment alone"
  }
  assert {
    condition     = [for one in ["case-waits", "job-stopped"] : aws_cloudwatch_metric_alarm.family_outside_identity_words["prod-${one}"].threshold] == [1, 2]
    error_message = "1 waits, 2 stands still"
  }
  assert {
    condition     = length(cloudflare_zero_trust_access_service_token.family_outside_identity) == 1 && length(aws_ssm_parameter.family_outside_identity) == 1
    error_message = "only staging is behind Access"
  }
  assert {
    condition     = [for ask in jsondecode(nonsensitive(output.asks)) : lookup(ask, "access", "none")] == ["none", "/family-outside/identity-stage-access"] && !strcontains(nonsensitive(output.asks), "ecret")
    error_message = "the settings name the token's place and don't hold it"
  }
  assert {
    condition     = [for site in jsondecode(aws_lambda_function.family_waiting[0].environment[0].variables.SITES) : length(site.alarms)] == [6, 6]
    error_message = "every alarm that calls for a person is looked at"
  }
  assert {
    condition     = length(aws_iam_role.family_waiting_numbers_stage) == 1 && length(aws_iam_role.family_waiting_numbers_prod) == 1
    error_message = "one role in each account"
  }
}
'''

if __name__ == "__main__":
    unittest.main()
