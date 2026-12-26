#!/usr/bin/env python3
"""Family production's restores (family-production-restores.tf), planned as a whole with stand-ins for AWS: off nothing is there, the steps come in their order,
and what one part names is what the other makes. No credentials, no call."""

from datetime import datetime, timedelta, timezone
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PARTS = ("family-production-restores.tf", "family-recovery-key.tf", "family-owner-sign-in.tf", "family-restore-rules.tf", "family-recovery-key-ready.tf", "family-prod-environments.tf", "family-test-phase.tf")
MODULES = ("family-key-copies", "family-restore-tasks", "family-recovery-key", "family-owner-sign-in", "family-restore-rules")
BACKUP, MAIN = "111122223333", "444455556666"
# what the rest of the repository gives them
REST = f'''
terraform {{
  required_providers {{
    aws = {{
      source                = "hashicorp/aws"
      configuration_aliases = [aws.family, aws.family_backup]
    }}
    github = {{
      source                = "integrations/github"
      configuration_aliases = [github.dolphin_labs_ci]
    }}
  }}
}}
variable "aws_region" {{ default = "us-west-1" }}
data "aws_caller_identity" "current" {{}}
resource "aws_iam_openid_connect_provider" "family_github" {{
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}}
resource "aws_organizations_organization" "security" {{}}
resource "aws_sns_topic" "cost_alerts" {{ name = "example-alerts" }}
module "family_account" {{ source = "./stand-ins/account" }}
module "family_backup_account" {{ source = "./stand-ins/account" }}
module "family_prod_account" {{ source = "./stand-ins/account-prod" }}
module "family_backup_alerts" {{
  count  = local.alerts ? 1 : 0
  source = "./stand-ins/alerts"
}}
module "family_rehearsal" {{
  for_each = {{}}
  source   = "./stand-ins/alerts"
}}
module "family_restore_stage" {{
  for_each = {{}}
  source   = "./stand-ins/alerts"
}}
module "family_key_copies_stage" {{
  for_each = {{}}
  source   = "./stand-ins/alerts"
}}
module "family_staging_alerts" {{
  count  = 0
  source = "./stand-ins/alerts"
}}
locals {{
  alerts                         = true
  family_primary_region          = "us-west-1"
  family_rehearsal_tried         = {{}}
  family_weekly_restore_enabled  = false
  family_prod_dump_image_enabled = false
  family_erasure_ledger_name     = "family-backup-erasure"
  browser_manager_owner          = "owner@example.com"
  people                         = {{ family_restore_codes = "codes@example.com" }}
  dolphin_labs_ci_repository     = "dolphin-labs"
  family_key_broker_federation   = {{ stage = {{ issuer_url = "https://stage.example.com/aws-federation" }} }}
  family_production_appliers     = {{ bootstrap_role_name = "FamilyAccountBootstrapRole", pinned_role_arn = "arn:aws:iam::{MAIN}:role/example-jumpbox" }}
}}
output "made" {{
  value = {{
    copies   = {{ for env, one in module.family_key_copies_prod : env => one.copies }}
    restores = {{ for env, one in module.family_restore_prod : env => one.restores }}
    people   = local.family_owner_people.prod
    rules    = {{ for env, one in module.family_restore_prod : env => one.rule_inputs }}
  }}
}}
'''
ACCOUNT = f'''
output "account_id" {{ value = "{BACKUP}" }}
output "guardrails" {{ value = {{ target = "ou-example", name = "example", content = "OnlyACertifiedHardwareKey NoCodeFromAnApp NorIsOneMade DenyAccessKeys" }} }}
'''
PROD = "333333333333"  # where Family itself runs in production
ALERTS = f'''
output "ingress_topic_arn" {{ value = "arn:aws:sns:us-west-1:{BACKUP}:example-ingress" }}
output "copies" {{ value = {{ bucket = "", log_group = "" }} }}
output "restored" {{ value = {{}} }}
output "rehearsal_runner" {{ value = null }}
output "roles" {{ value = {{}} }}
output "people" {{ value = [] }}
'''
MOCK = ''.join(f'''
mock_provider "aws" {{
{f'  alias = "{alias}"' if alias else ""}
  mock_data "aws_caller_identity" {{ defaults = {{ account_id = "{BACKUP if alias else MAIN}" }} }}
  mock_resource "aws_iam_role" {{ defaults = {{ arn = "arn:aws:iam::{BACKUP if alias else MAIN}:role/example" }} }}
  mock_resource "aws_lambda_function" {{ defaults = {{ arn = "arn:aws:lambda:us-west-1:{BACKUP if alias else MAIN}:function:example" }} }}
  mock_resource "aws_sns_topic" {{ defaults = {{ arn = "arn:aws:sns:us-west-1:{BACKUP if alias else MAIN}:example" }} }}
}}
''' for alias in ("", "family", "family_backup")) + 'mock_provider "github" {\n  alias = "dolphin_labs_ci"\n}\n'


class Together(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory(prefix="family-production-restores-")
        cls.addClassCleanup(cls.folder.cleanup)
        cls.here = Path(cls.folder.name)
        for name in MODULES:
            shutil.copytree(ROOT / "modules" / name, cls.here / "modules" / name, ignore=shutil.ignore_patterns(".terraform*", "tests"))
        for script in (ROOT / "scripts").glob("family-*.py"):
            (cls.here / "scripts").mkdir(exist_ok=True)
            shutil.copy(script, cls.here / "scripts")
        for name, text in (("account", ACCOUNT), ("account-prod", ACCOUNT.replace(BACKUP, PROD)), ("alerts", ALERTS)):
            (cls.here / "stand-ins" / name).mkdir(parents=True)
            (cls.here / "stand-ins" / name / "main.tf").write_text(text)
        (cls.here / "tests").mkdir()
        cls.set()
        (cls.here / "tests/none.tftest.hcl").write_text(MOCK)
        ran = subprocess.run(["terraform", "init", "-backend=false", "-input=false", f"-plugin-dir={ROOT / '.terraform/providers'}"], cwd=cls.here, capture_output=True, text=True, timeout=120)
        assert ran.returncode == 0, ran.stderr[-3000:]

    @classmethod
    def set(cls, alerts=True, people=None, stands=False, **changes):
        """The files as they stand, with some of production's settings changed: {"place": "true"}, and "sign_in.enabled" or "key.enabled" for the other two."""
        texts = {name: (ROOT / name).read_text() for name in PARTS}
        # Whatever staging's key is, its store and place aren't in this plan.
        texts[PARTS[1]], n = re.subn(r"(?m)^(      enabled   = )(?:true|false)\b", r"\1false", texts[PARTS[1]])
        assert n == 1
        for setting, off in {} if stands else {"copies": "false", "place": "false", "armed": "false", "key__enabled": "false", "key__practised": "null", "key__rules_on": "false", "key__by_hand": "null", "top__family_production_copier": "null"}.items():
            changes.setdefault(setting, off)  # each step is tried from off, whatever is on by now
        for setting, value in changes.items():
            where, name = setting.split("__") if "__" in setting else ("restores", setting)
            file, head = {"restores": (PARTS[0], r"^  family_production_restores = \{\n"), "key": (PARTS[1], r"^    prod = \{\n"), "sign_in": (PARTS[2], r"^    prod = \{\n"),
                          "top": (PARTS[0], r"^locals \{\n"), "rules": (PARTS[3], r"^locals \{\n"), "test": (PARTS[6], r"^    prod = \{\n")}[where]
            start = re.search(head, texts[file], re.M).end()
            rest, n = re.subn(r"^(\s+%s\s+= ).*$" % name, lambda m: m[1] + value, texts[file][start:], count=1, flags=re.M)
            assert n == 1, setting
            texts[file] = texts[file][:start] + rest
        for name, text in texts.items():
            (cls.here / name).write_text(text)
        text = REST if alerts else REST.replace("alerts                         = true", "alerts                         = false")
        (cls.here / "rest.tf").write_text(text if people is None else text.replace('{ family_restore_codes = "codes@example.com" }', people))

    def plan(self, checks=(), alerts=True, people=None, stands=False, **changes):
        """What Terraform says, and whether it went through. It stops at the plan."""
        self.set(alerts, people, stands, **changes)
        (self.here / "tests/none.tftest.hcl").write_text(MOCK + 'run "it" {\n  command = plan\n' + "".join('  assert {\n    condition = %s\n    error_message = "no"\n  }\n' % c for c in checks) + "}\n")
        ran = subprocess.run(["terraform", "test", "-no-color", "-verbose"], cwd=self.here, capture_output=True, text=True, timeout=170)
        return ran.returncode == 0, ran.stdout + ran.stderr

    TEST_PHASE = {"copies": "true", "place": "true", "key__enabled": "true"}  # step 1 of README, "The test phase"
    DESIGN = {"test__machine_approves": "false", "test__trial_waits_hours": "24", "test__also": "[]"}
    FIRST = {**TEST_PHASE, "sign_in__enabled": "true", "sign_in__code_mailbox": "false", **DESIGN}

    COPIER = '{ issuer_url = "https://prod.example.com/aws-federation", audience = "sts.amazonaws.com", subject = "example:copier" }'
    STAND_INS = {"aws_iam_openid_connect_provider.family_github", "aws_organizations_organization.security", "aws_sns_topic.cost_alerts"}

    def added(self, text):
        made = set(re.findall(r"^\s+# (\S+) will be created$", text, re.M)) - self.STAND_INS
        return {one for one in made if "family_prod" not in one.split("[")[0] or not one.startswith("github_repository_environment")  or "restore_image" in one}  # those of the releases are there before

    def test_what_stands_there_is_planned(self):
        good, says = self.plan(stands=True)
        self.assertTrue(good, says[-3000:])

    def test_off_nothing_is_there(self):
        good, says = self.plan()
        self.assertTrue(good, says[-3000:])
        self.assertEqual(self.added(says), set())

    def test_the_first_step_is_one_change_and_nobody_can_write_a_copy_yet(self):
        good, says = self.plan(checks=(
            'output.made.copies.prod.role_arn == null && output.made.copies.prod.bucket == "family-prod-key-copies-%s"' % BACKUP,
            'output.made.restores.prod.cluster == "family-prod-restores" && output.made.rules.prod.person_role == "family-prod-restore-person"',
        ), **self.FIRST)
        self.assertTrue(good, says[-3000:])
        made = self.added(says)
        for one in ('module.family_key_copies_prod["prod"].aws_s3_bucket.copies', 'module.family_owner_sign_in_prod["prod"].aws_iam_user.owner["everyday"]', 'module.family_recovery_key_prod["prod"].aws_kms_key.recovery',
                    'aws_iam_role.family_prod_restore_image["prod"]', "aws_iam_openid_connect_provider.family_backup_github[0]", 'aws_iam_role.family_recovery_key_ready_prod["prod"]',
                    'github_actions_environment_variable.family_prod_restore_image["FAMILY_RESTORE_PRACTICE_KEY_ARN"]', 'aws_lambda_function.family_owner_look["prod"]'):
            self.assertIn(one, made)
        self.assertIn('module.family_restore_prod["prod"].aws_s3_bucket_lifecycle_configuration.evidence', made)
        self.assertIn(f"arn:aws:iam::{PROD}:role/family-prod-restore-list", says)
        self.assertFalse([one for one in made if "copier" in one or "task_definition" in one or "policy_attachment.rule" in one], "no service writes, nothing can run, and no rule is on yet")

    def test_in_the_test_phase_a_machine_approves_and_the_code_goes_to_one_mailbox(self):
        good, says = self.plan(checks=(
            'join("; ", module.family_recovery_key_prod["prod"].recovery_key.loosened) == "a machine approves and starts a restore; a trial doesn\'t wait a day; the commit of an accepted program is only stated"',
            'module.family_recovery_key_prod["prod"].recovery_key.code_to == "message" && module.family_recovery_key_prod["prod"].recovery_key.shows_code == "no" && module.family_recovery_key_prod["prod"].recovery_key.trial_waits == "0"',
            "length(output.made.people) == 0",
            'output.family_key_copies_prod.bucket == "family-prod-key-copies-%s" && output.family_key_copies_prod.log_group == "/family/family-prod-key-copies" && output.family_key_copies_prod.role_arn == null' % BACKUP,
        ), sign_in__code_mailbox="true", **self.TEST_PHASE)
        self.assertTrue(good, says[-3000:])
        self.assertFalse([one for one in self.added(says) if "owner_sign_in" in one or "family_owner_look" in one or "copier" in one or "task_definition" in one or "policy_attachment.rule" in one])
        self.assertRegex(re.search(r'# module\.family_restore_prod\["prod"\]\.aws_sns_topic_subscription\.owner will be created\n(.*?)\n    }', says, re.S)[1], r'endpoint +(\+ |= )*"codes@example\.com"')
        for people in ("{}", '{ family_restore_codes = "Owner@example.com" }'):
            self.assertFalse(self.plan(people=people, sign_in__code_mailbox="true", **self.TEST_PHASE)[0], people)  # nobody would get a code, or the wrong device
        self.assertFalse(self.plan(test__machine_sees_codes="true", **self.TEST_PHASE)[0], "never in production")

    def test_the_first_apply_needs_no_mailbox_and_the_rules_do(self):
        good, says = self.plan(people="{}", **self.TEST_PHASE)
        self.assertTrue(good, says[-3000:])
        rules = dict(key__practised='{ on = "2027-01-05", in = "#1234" }', key__rules_on="true", rules__family_restores=(
            '{ prod = merge(module.family_restore_prod["prod"].rule_inputs, { account_id = "%s", region = "us-west-1", apply_role = "FamilyAccountBootstrapRole", rules_on = true }) }' % BACKUP))
        good, says = self.plan(**self.TEST_PHASE, **rules)
        self.assertFalse(good)
        self.assertIn("waits for a code that no program sees", " ".join(says.split()))
        good, says = self.plan(sign_in__code_mailbox="true", **self.TEST_PHASE, **rules)
        self.assertTrue(good, says[-3000:])

    def test_afterwards_the_plan_is_refused_without_the_owners_sign_in(self):
        self.assertFalse(self.plan(**self.TEST_PHASE, **self.DESIGN)[0])

    def test_a_copy_is_opened_by_hand_only_shortly_before_its_time(self):
        later = lambda **by: (datetime.now(timezone.utc) + timedelta(**by)).strftime("%Y-%m-%dT%H:%M:00Z")
        ends = 'module.family_recovery_key_prod["prod"].recovery_key.by_hand_until == %s'
        for until, open_ in ((later(minutes=100), True), (later(minutes=130), False), (later(minutes=-1), False)):
            good, says = self.plan((ends % (f'"{until}"' if open_ else "null"),), key__by_hand='{ until = "%s", in = "#1234" }' % until, **self.TEST_PHASE)
            self.assertTrue(good, (until, says[-3000:]))
        for wrong in ('{ until = "tomorrow", in = "#1234" }', '{ until = "%s", in = "later" }' % later(minutes=100)):
            self.assertFalse(self.plan(key__by_hand=wrong, **self.TEST_PHASE)[0], wrong)

    def test_no_part_comes_without_what_it_needs(self):
        for left_out in ("copies", "place", "key__enabled", "sign_in__enabled"):
            if left_out == "key__enabled":
                continue  # the store and the place may stand without the key: nothing can be sealed or opened then
            good, says = self.plan(**{name: value for name, value in self.FIRST.items() if name != left_out})
            self.assertFalse(good, left_out)
            if left_out == "copies":
                self.assertIn("The recovery key comes with the store", says)
        self.assertFalse(self.plan(alerts=False, **self.FIRST)[0], "the backup account's alerts come first")

    def test_the_service_comes_after_the_store_and_with_an_issuer_of_its_own(self):
        good, says = self.plan(top__family_production_copier=self.COPIER, **self.FIRST)
        self.assertTrue(good, says[-3000:])
        self.assertEqual({one for one in self.added(says) if "copier" in one},
                         {'aws_iam_openid_connect_provider.family_prod_copier["prod"]', 'module.family_key_copies_prod["prod"].aws_iam_role.copier[0]', 'module.family_key_copies_prod["prod"].aws_iam_role_policy.copier[0]'})
        self.assertFalse(self.plan(top__family_production_copier=self.COPIER)[0], "not before the store")
        self.assertFalse(self.plan(top__family_production_copier=self.COPIER.replace("//prod.", "//stage."), **self.FIRST)[0], "never staging's")
        self.assertFalse(self.plan(armed="true", **self.FIRST)[0], "no alarm about a missing copy before anybody can write one, and the service's sign-in doesn't go while it's armed")

    def test_the_code_goes_to_one_mailbox_alone_or_nothing_is_planned(self):
        asks = ('module.family_restore_prod["prod"].rule_inputs.alarm.subscriptions == 1',)
        good, says = self.plan(asks, **{**self.FIRST, "sign_in__code_mailbox": "true"})
        self.assertTrue(good, says[-3000:])
        subscribed = re.search(r'# module\.family_restore_prod\["prod"\]\.aws_sns_topic_subscription\.owner will be created\n(.*?)\n    }', says, re.S)[1]
        self.assertRegex(subscribed, r'endpoint +(\+ |= )*"codes@example\.com"')
        self.assertRegex(says, r'"?SHOWS_CODE"? += "no"')
        usual = self.plan(**self.FIRST)[1]
        self.assertRegex(re.search(r'# module\.family_restore_prod\["prod"\]\.aws_sns_topic_subscription\.owner will be created\n(.*?)\n    }', usual, re.S)[1], r'endpoint +(\+ |= )*"owner@example\.com"')
        self.assertRegex(usual, r'"?SHOWS_CODE"? += "yes"')
        self.assertFalse(self.plan(**{**self.FIRST, "sign_in__code_mailbox": "true", "sign_in__clean_device": "true"})[0], "one way at a time")
        for people, words in (("{}", "one address"), ('{ family_restore_codes = "Owner@example.com" }', "not the owner's usual one")):
            good, says = self.plan(people=people, **{**self.FIRST, "sign_in__code_mailbox": "true"})
            self.assertFalse(good, people)

    def test_the_rules_come_last(self):
        practised = dict(key__practised='{ on = "2027-02-01", in = "#1234" }', key__rules_on="true")
        starts = '{ prod = merge(module.family_restore_prod["prod"].rule_inputs, { account_id = "%s", region = "us-west-1", apply_role = "FamilyAccountBootstrapRole", rules_on = %%s }) }' % BACKUP
        good, says = self.plan(rules__family_restores=starts % "true", **self.FIRST, **practised)
        self.assertTrue(good, says[-3000:])
        for before in (dict(rules__family_restores=starts % "false", **practised), practised, dict(rules__family_restores=starts % "true", key__rules_on="true")):
            self.assertFalse(self.plan(**self.FIRST, **before)[0], before)


class SameAsStaging(unittest.TestCase):
    """What stays for good in production's safe, and the rules around it, is what staging runs: the same modules, given the same but for the account, its name and what is listed here."""

    APART = {
        "family_key_copies": {"federation": "each environment's own issuer"},
        "family_recovery_key": {"rehearsal": "staging alone has one"},
        "family_owner_sign_in": {},
    }
    ONE_WORD = (  # production's word for the same thing, and staging's
        ("module.family_backup_account", "module.family_account"), ("module.family_backup_alerts", "module.family_staging_alerts"), ("aws.family_backup", "aws.family"), ("local.family_primary_region", "var.aws_region"),
        ("${local.family_production_appliers.bootstrap_role_name}", "OrganizationAccountAccessRole"), ("local.family_production_restores.armed", "var.family_key_copies_stage_armed"), ("family-prod", "family-stage"), (".prod", ".stage"),
    )

    def given(self, module, env):
        text = next(found[1] for file in ROOT.glob("*.tf") if (found := re.search(r'^module "%s_%s" \{\n(.*?)^\}' % (module, env), file.read_text(), re.M | re.S)))
        text = re.sub(r"(?m)\s*(?<!\S)#.*$", "", text)
        if env == "prod":
            for theirs, ours in self.ONE_WORD:
                text = text.replace(theirs, ours)
        found = {m[1]: " ".join(m[2].split()) for m in re.finditer(r"(?ms)^  (\w+)\s+= (.*?)(?=^  \w+\s+= |\Z)", re.sub(r"(?ms)^  providers = \{.*?^  \}\n", lambda m: m[0].replace("providers = {", "providers  = {"), text))}
        found.pop("for_each")  # when it's there, not what it is
        return found

    def test_the_safe_its_key_and_the_sign_in_are_given_the_same(self):
        for module, apart in self.APART.items():
            stage, prod = self.given(module, "stage"), self.given(module, "prod")
            self.assertGreater(len(stage), 8, module)
            self.assertEqual({name for name in stage.keys() | prod.keys() if stage.get(name) != prod.get(name)}, set(apart), module)

    def test_no_module_does_anything_else_by_the_environments_name(self):
        """So the text of each rule that was tried on staging is production's, with the other name in it."""
        for module in self.APART:
            for file in (ROOT / "modules" / module.replace("_", "-")).glob("*.tf"):
                for number, line in enumerate(file.read_text().splitlines(), 1):
                    if re.search(r'"(family-)?(stage|staging|prod|production)"|var\.name\s*[!=]=', line.split("#")[0]):
                        self.assertRegex(line, r'^\s+(condition|ENVIRONMENT)\s+= |meant = who == "everyday" && var\.name != "family-stage" \? 2 : 1',
                                         f"{file.name}:{number}")  # a check of what was given may name one, a function is told where it runs, and the look is told how many keys are meant


class WhoSeesTheCode(unittest.TestCase):
    def test_the_window_shows_it_only_where_the_owner_said_that_no_program_reaches_it(self):
        """One setting decides, by itself: without clean_device the function is told "message", whatever else is set."""
        root, module = (ROOT / "family-recovery-key.tf").read_text(), (ROOT / "modules/family-recovery-key/main.tf").read_text()
        self.assertEqual(sorted(re.findall(r"^  code_in_window\s+= (.*)$", root, re.M)), ["local.family_owner_sign_in.prod.clean_device", "local.family_owner_sign_in.stage.clean_device"])
        # A machine sees it on staging alone, by one word that production's functions refuse to run with (modules/family-recovery-key/tests/test_approver.py).
        phase = (ROOT / "family-test-phase.tf").read_text()
        self.assertEqual(re.findall(r"^      machine_sees_codes\s+= (\w+)", phase, re.M), ["true", "false"])
        self.assertEqual(re.findall(r"^  code_to\s+= (.*)$", module, re.M), ['var.test_phase.machine_sees_codes && length(var.people) == 0 ? "machine" : var.code_in_window && length(var.people) > 0 ? "person" : "message"'])
        self.assertEqual(module.count("CODE_TO"), 1)
        self.assertEqual(re.findall(r"^      clean_device\s+= (\w+)$", (ROOT / "family-owner-sign-in.tf").read_text(), re.M), ["false", "false"])


class WhoReadsWhetherACopyWasOpened(unittest.TestCase):
    def test_one_workflow_on_main_in_one_environment_and_one_value(self):
        text = (ROOT / "family-recovery-key-ready.tf").read_text()
        for env, workflow, where, account in (("", "deploy-family-identity.yml", "cloudflare-deploy", "family"), ("_prod", "deploy-family-identity-prod.yml", "family-identity-prod-look", "family_backup")):
            role = re.search(r'^resource "aws_iam_role" "family_recovery_key_ready%s" \{\n(.*?)^\}' % env, text, re.M | re.S)[1]
            self.assertIn(f"provider             = aws.{account}\n", role)
            for claim in (f':environment:{where}"', '"refs/heads/main"', f'/.github/workflows/{workflow}@refs/heads/main"', ':aud"              = "sts.amazonaws.com"'):
                self.assertEqual(role.count(claim), 1, claim)
            policy = re.search(r'^resource "aws_iam_role_policy" "family_recovery_key_ready%s" \{\n(.*?)^\}' % env, text, re.M | re.S)[1]
            self.assertIn('Statement = [{ Effect = "Allow", Action = "ssm:GetParameter", Resource = each.value }]', policy)
        self.assertIn("parameter/family/family-prod-recovery/ready", text)
        self.assertNotRegex(text, "(?i)secret")  # that environment gets no deploy token from here


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
