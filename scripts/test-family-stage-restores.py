#!/usr/bin/env python3
"""Staging's store for the copies of the keys, the key that opens them and the place for a restore, planned together, off as they stand and switched on, with stand-ins for AWS.
They come in one apply, as production's do. No credentials, no call. The stand-ins are those of scripts/test-family-production-restores.py."""

import importlib.util
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("production_restores", ROOT / "scripts/test-family-production-restores.py")
production = importlib.util.module_from_spec(spec)
spec.loader.exec_module(production)

PARTS = (*production.PARTS, "family-key-copies.tf", "family-restore-tasks.tf")
# what switches staging's on
ON = {"family-key-copies.tf": r'variable "family_key_copies_stage_enabled" \{\n  type        = bool\n  default     = ', "family-recovery-key.tf": r"    stage = \{\n      enabled   = ", "family-restore-tasks.tf": r"    stage = \{\n      enabled         = "}
BROKER = '''output "broker" {
  value = { oidc_provider_arn = "arn:aws:iam::%s:oidc-provider/stage.example.com/aws-federation", audience = "sts.amazonaws.com", subject = "example-stage:key-broker" }
}
''' % production.BACKUP


def rest():
    """What the rest of the repository gives them: as for production's, but staging's three modules are the real ones, and its alerts and key broker are there."""
    text = production.REST
    for name in ("family_restore_stage", "family_key_copies_stage", "family_staging_alerts"):
        text, n = re.subn(r'module "%s" \{\n(?:  .*\n)*?\}\n' % name, "", text)
        assert n == 1, name
    text, n = re.subn(r"family_key_broker_federation\s+= .*", 'family_key_broker_federation = { stage = { issuer_url = "https://stage.example.com/aws-federation", audience = "sts.amazonaws.com", subject = "example-stage:key-broker" } }', text)
    assert n == 1
    return text + '''module "family_staging_alerts" {
  count  = 1
  source = "./stand-ins/alerts"
}
module "family_key_broker_stage" {
  for_each = { stage = true }
  source   = "./stand-ins/broker"
}
'''


class Staging(production.Together):
    @classmethod
    def set(cls, alerts=True, people=None, stands=True):
        (cls.here / "stand-ins/broker").mkdir(parents=True, exist_ok=True)
        (cls.here / "stand-ins/broker/main.tf").write_text(BROKER)
        for name in PARTS:
            text = (ROOT / name).read_text()
            # production's part has a test of its own, and is off in this one whatever stands there
            for setting in {"family-production-restores.tf": ("copies", "place", "armed"), "family-recovery-key.tf": ("enabled {8,}",)}.get(name, ()):
                text, n = re.subn(r"(?m)^(    (?:  )?%s\s+= )true\b" % setting, r"\1false", text)
            if not stands and name in ON:
                text, n = re.subn(ON[name] + "false", lambda m: m[0][:-5] + "true", text, count=1)
                assert n == 1, name
            if name == "family-recovery-key.tf":
                text, n = re.subn(r"(?m)^(      by_hand {8,}= ).*$", r"\1null", text)
                assert n == 1
            if name == "family-production-restores.tf":
                text, n = re.subn(r"(?m)^(  family_production_copier = ).*$", r"\1null", text)
                assert n == 1
            (cls.here / name).write_text(text)
        (cls.here / "rest.tf").write_text(rest())

    def test_off_nothing_is_there(self):
        good, says = self.plan(stands=True)
        self.assertTrue(good, says[-3000:])
        self.assertEqual(self.added(says), set())

    def test_switched_on_it_is_one_plan(self):
        good, says = self.plan()
        self.assertTrue(good, says[-3000:])
        made = self.added(says)
        for one in ("module.family_key_copies_stage[\"stage\"].aws_s3_bucket.copies", "module.family_key_copies_stage[\"stage\"].aws_iam_role.copier[0]", "module.family_recovery_key_stage[\"stage\"].aws_kms_key.recovery",
                    "module.family_restore_stage[\"stage\"].aws_ecs_cluster.restores"):
            self.assertIn(one, made)
        # Nobody may set when the records end once the bucket has its rule, the applying role neither. So both come in one apply, the end first.
        self.assertIn('module.family_restore_stage["stage"].aws_s3_bucket_lifecycle_configuration.records', made)
        tasks = (ROOT / "modules/family-restore-tasks/main.tf").read_text()
        rule = re.search(r'^resource "aws_s3_bucket_policy" "records" \{\n(.*?)^\}', tasks, re.M | re.S)[1]
        self.assertIn("depends_on = [aws_s3_bucket_lifecycle_configuration.records]", " ".join(rule.split()))
        self.assertIn('"s3:PutLifecycleConfiguration"', rule)
        self.assertFalse([one for one in made if "policy_attachment.rule" in one or "task_definition" in one], "no rule on the key yet, and nothing can run")


# only this file's own test: the others are production's
for name in [name for name in dir(Staging) if name.startswith("test_") and name not in vars(Staging)]:
    setattr(Staging, name, None)
del production.Together


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
