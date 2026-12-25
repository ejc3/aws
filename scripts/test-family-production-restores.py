#!/usr/bin/env python3
"""Family production's restores (family-production-restores.tf), planned as a whole with stand-ins for AWS: off nothing is there, the steps come in their order,
and what one part names is what the other makes. No credentials, no call."""

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PARTS = ("family-production-restores.tf", "family-recovery-key.tf", "family-owner-sign-in.tf", "family-restore-rules.tf", "family-recovery-key-ready.tf", "family-prod-environments.tf")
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
module "family_key_broker_prod" {{
  for_each = local.service_keys ? {{ prod = true }} : {{}}
  source   = "./stand-ins/service"
}}
module "family_key_locks_prod" {{
  for_each = module.family_key_broker_prod
  source   = "./stand-ins/service"
}}
module "family_staging_alerts" {{
  count  = 0
  source = "./stand-ins/alerts"
}}
locals {{
  alerts                         = true
  service_keys                   = true
  family_primary_region          = "us-west-1"
  family_rehearsal_tried         = {{}}
  family_weekly_restore_enabled  = false
  family_erasure_ledger_name     = "family-backup-erasure"
  browser_manager_owner          = "owner@example.com"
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
    whole    = {{ there = local.family_prod_whole_restore, serves = local.family_prod_whole_serves }}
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
SERVICE = '''
output "broker" { value = { key_arns = ["arn:aws:kms:us-west-1:777788889999:key/mrk-0123456789abcdef", "arn:aws:kms:us-west-2:777788889999:key/mrk-0123456789abcdef"] } }
output "locks" { value = { table_arns = [for region in ["us-west-1", "us-west-2"] : "arn:aws:dynamodb:${region}:777788889999:table/family-prod-key-locks"] } }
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
        for name, text in (("account", ACCOUNT), ("account-prod", ACCOUNT.replace(BACKUP, PROD)), ("alerts", ALERTS), ("service", SERVICE)):
            (cls.here / "stand-ins" / name).mkdir(parents=True)
            (cls.here / "stand-ins" / name / "main.tf").write_text(text)
        (cls.here / "tests").mkdir()
        cls.set()
        (cls.here / "tests/none.tftest.hcl").write_text(MOCK)
        ran = subprocess.run(["terraform", "init", "-backend=false", "-input=false", f"-plugin-dir={ROOT / '.terraform/providers'}"], cwd=cls.here, capture_output=True, text=True, timeout=120)
        assert ran.returncode == 0, ran.stderr[-3000:]

    @classmethod
    def set(cls, alerts=True, service_keys=True, **changes):
        """The files as they stand, with some of production's settings changed: {"place": "true"}, and "sign_in.enabled" or "key.enabled" for the other two."""
        texts = {name: (ROOT / name).read_text() for name in PARTS}
        for setting, value in changes.items():
            where, name = setting.split("__") if "__" in setting else ("restores", setting)
            file, head = {"restores": (PARTS[0], r"^  family_production_restores = \{\n"), "key": (PARTS[1], r"^    prod = \{\n"), "sign_in": (PARTS[2], r"^    prod = \{\n"),
                          "top": (PARTS[0], r"^locals \{\n"), "rules": (PARTS[3], r"^locals \{\n")}[where]
            start = re.search(head, texts[file], re.M).end()
            rest, n = re.subn(r"^(\s+%s\s+= ).*$" % name, lambda m: m[1] + value, texts[file][start:], count=1, flags=re.M)
            assert n == 1, setting
            texts[file] = texts[file][:start] + rest
        for name, text in texts.items():
            (cls.here / name).write_text(text)
        rest = REST
        for name, on in (("alerts", alerts), ("service_keys", service_keys)):
            rest = rest if on else re.sub(r"(  %s +)= true" % name, r"\1= false", rest)
        (cls.here / "rest.tf").write_text(rest)

    def plan(self, checks=(), alerts=True, service_keys=True, **changes):
        """What Terraform says, and whether it went through. It stops at the plan."""
        self.set(alerts, service_keys, **changes)
        (self.here / "tests/none.tftest.hcl").write_text(MOCK + 'run "it" {\n  command = plan\n' + "".join('  assert {\n    condition = %s\n    error_message = "no"\n  }\n' % c for c in checks) + "}\n")
        ran = subprocess.run(["terraform", "test", "-no-color", "-verbose"], cwd=self.here, capture_output=True, text=True, timeout=170)
        return ran.returncode == 0, ran.stdout + ran.stderr

    FIRST = {"copies": "true", "place": "true", "key__enabled": "true", "sign_in__enabled": "true"}

    COPIER = '{ issuer_url = "https://prod.example.com/aws-federation", audience = "sts.amazonaws.com", subject = "example:copier" }'
    STAND_INS = {"aws_iam_openid_connect_provider.family_github", "aws_organizations_organization.security", "aws_sns_topic.cost_alerts"}

    def added(self, text):
        made = set(re.findall(r"^\s+# (\S+) will be created$", text, re.M)) - self.STAND_INS
        return {one for one in made if "family_prod" not in one.split("[")[0] or not one.startswith("github_repository_environment")  or "restore_image" in one}  # those of the releases are there before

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

    def test_no_part_comes_without_what_it_needs(self):
        for left_out in self.FIRST:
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

    def test_what_a_whole_restore_needs_in_the_other_account_is_a_change_of_its_own_after_the_safe(self):
        before = self.added(self.plan(**self.FIRST)[1])
        good, says = self.plan(checks=(
            'output.made.whole.there.role_arn == "arn:aws:iam::%s:role/family-prod-key-copies-restore"' % BACKUP,
            'output.made.whole.serves.wrapping_key == "arn:aws:kms:us-west-1:777788889999:key/mrk-0123456789abcdef" && length(output.made.whole.serves.lock_tables) == 2',
        ), whole="true", **self.FIRST)
        self.assertTrue(good, says[-3000:])
        self.assertEqual(self.added(says) - before, {"terraform_data.family_prod_whole_restore[0]", 'module.family_restore_prod["prod"].aws_vpc_endpoint.tables[0]'})
        self.assertFalse(before - self.added(says))
        self.assertTrue(self.plan(checks=("output.made.whole.there == null && output.made.whole.serves == null",), **self.FIRST)[0])
        self.assertFalse(self.plan(whole="true", service_keys=False, **self.FIRST)[0], "after production's own keys")
        self.assertFalse(self.plan(whole="true")[0], "after the safe")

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
        "family_recovery_key": {"rehearsal": "staging alone has one", "serves": "production alone restores the service itself; staging tries that on its rehearsal"},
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
