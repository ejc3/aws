#!/usr/bin/env python3
"""lights-prod-guard.tf: the constellation account's administrator (constellation-terraform, which two dev boxes can take)
can neither read nor change what Lights production keeps there. The policies are compared by what they decide: each is
filled in with made-up ids and asked about a caller, an action and a resource."""
import fnmatch
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "lights-prod-guard.tf").read_text()
ERASURE = (ROOT / "lights-erasure.tf").read_text()
ARCHIVES = (ROOT / "lights-prod-archives.tf").read_text()
CODE = "\n".join(l for l in TF.splitlines() if not l.lstrip().startswith("#"))
ACCOUNT, REGION = "111122223333", "us-west-1"
IAM = "arn:aws:iam::%s" % ACCOUNT
ADMIN, WORKER = IAM + ":role/OrganizationAccountAccessRole", IAM + ":user/lights-photos-worker-prod"
JOB, SCHEDULER = IAM + ":role/lights-erasure-prod", IAM + ":role/lights-erasure-prod-scheduler"
APPLIER, ROOT_USER, OUTSIDER = IAM + ":role/constellation-terraform", IAM + ":root", "arn:aws:iam::444455556666:role/any"
HERE = "%s:%s" % (REGION, ACCOUNT)


def fill(text):
    values = {"local.constellation_account_id": ACCOUNT, "var.aws_region": REGION}
    for name, value in re.findall(r'(?m)^  (lights_prod_guard_\w+)\s+= "(.*)"$', CODE):
        values["local." + name] = re.sub(r"\$\{([\w.]+)\}", lambda m: values[m.group(1)], value)
    buckets = [re.sub(r"\$\{([\w.]+)\}", lambda m: values[m.group(1)], b) for b in
               re.findall(r'"(arn:aws:s3:::[^"]+)"', re.search(r"lights_prod_guard_buckets = \[(.*?)\n  \]", CODE, re.S).group(1))]
    text = text.replace('concat(local.lights_prod_guard_buckets, [for b in local.lights_prod_guard_buckets : "${b}/*"])',
                        "[%s]" % ", ".join('"%s"' % r for b in buckets for r in (b, b + "/*")))
    text = re.sub(r"\$\{([\w.]+)\}", lambda m: values[m.group(1)], text)
    return re.sub(r"local\.lights_prod_guard_(?:admin|user|job|scheduler)\b", lambda m: '"%s"' % values[m.group(0)], text)


def policy(name):
    body = re.search(r"(?ms)^  lights_prod_guard_%s = \{\n(.*?)^  \}\n" % name, CODE).group(1)
    got = []
    for part in re.split(r"\n      \{\n", fill(body))[1:]:
        one = lambda key: re.findall(r'"([^"]+)"', re.search(r"(?ms)^\s+%s\s+= (\[.*?\]|\"[^\"]*\")" % key, part).group(1))
        op = re.search(r'(\w+)\s*=\s*\{\s*"aws:PrincipalArn"\s*=', part)
        exempt = re.search(r'"aws:PrincipalArn" = (\[.*?\]|"[^"]*")', part)
        fn_arn = re.search(r'"lambda:FunctionArn" = (\[.*?\]|"[^"]*")', part)
        got.append({
            "sid": one("Sid")[0], "effect": one("Effect")[0],
            "action": one("Action") if re.search(r"(?m)^\s+Action\s*=", part) else None,
            "but": one("NotAction") if "NotAction" in part else [],
            "resource": one("Resource"),
            "op": op.group(1) if op else None,
            "exempt": re.findall(r'"([^"]+)"', exempt.group(1)) if exempt else [],
            "fn_arn": re.findall(r'"([^"]+)"', fn_arn.group(1)) if fn_arn else [],
        })
    return got


def denied(statements, who, action, resource, fn_arn=None):
    hit = lambda patterns, value: any(fnmatch.fnmatchcase(value, p) for p in patterns)
    def principal_hit(s):
        if s["op"] is None:
            return True
        if s["op"] == "ArnNotEquals":
            return who not in s["exempt"]
        if s["op"] == "ArnEquals":
            return who in s["exempt"]
        return False
    return any(s["effect"] == "Deny" and principal_hit(s) and hit(s["resource"], resource)
               and (not s["fn_arn"] or (fn_arn is not None and hit(s["fn_arn"], fn_arn)))
               and (hit(s["action"], action) if s["action"] else not hit(s["but"], action)) for s in statements)


RCP, SCP = policy("rcp"), policy("scp")
FILES = ["arn:aws:s3:::%s-prod-%s" % (b, ACCOUNT) for b in ("lights-gear-photos-archive", "lights-own-shows-archive", "lights-erasures")]
TOKEN = "arn:aws:secretsmanager:%s:secret:lights-erasure-prod/access-AbCdEf" % HERE
FUNCTION = "arn:aws:lambda:%s:function:lights-erasure-prod" % HERE


class GuardTests(unittest.TestCase):
    def test_nobody_else_reaches_the_files_or_the_token(self):
        for who in (APPLIER, ROOT_USER, OUTSIDER):
            for b in FILES:
                for action, on in (("s3:GetObject", b + "/a"), ("s3:PutObject", b + "/a"), ("s3:DeleteObject", b + "/a"), ("s3:DeleteObjectVersion", b + "/a"),
                                   ("s3:ListBucket", b), ("s3:PutBucketPolicy", b), ("s3:PutLifecycleConfiguration", b), ("s3:PutBucketVersioning", b), ("s3:DeleteBucket", b)):
                    self.assertTrue(denied(RCP, who, action, on), (who, action, on))
            for action in ("GetSecretValue", "PutSecretValue", "PutResourcePolicy", "DeleteSecret"):
                self.assertTrue(denied(RCP, who, "secretsmanager:" + action, TOKEN), (who, action))
        self.assertTrue(denied(RCP, WORKER, "secretsmanager:GetSecretValue", TOKEN))

    def test_nobody_else_changes_who_is_who_or_the_job(self):
        cases = [("iam:CreateAccessKey", WORKER), ("iam:UpdateAccessKey", WORKER), ("iam:PutUserPolicy", WORKER), ("iam:AttachUserPolicy", WORKER)]
        cases += [(a, r) for r in (ADMIN, JOB, SCHEDULER) for a in ("iam:UpdateAssumeRolePolicy", "iam:PutRolePolicy", "iam:AttachRolePolicy", "iam:DeleteRole", "iam:PassRole")]
        cases += [("lambda:%s" % a, FUNCTION) for a in ("UpdateFunctionCode", "UpdateFunctionConfiguration", "PutFunctionConcurrency", "AddPermission", "InvokeFunction", "DeleteFunction")]
        cases += [("scheduler:%s" % a, "arn:aws:scheduler:%s:schedule/default/lights-erasure-prod" % HERE) for a in ("UpdateSchedule", "DeleteSchedule")]
        cases += [("cloudwatch:%s" % a, "arn:aws:cloudwatch:%s:alarm:lights-erasure-prod-late" % HERE) for a in ("DeleteAlarms", "DisableAlarmActions", "PutMetricAlarm", "SetAlarmState")]
        cases += [("logs:DeleteLogGroup", "arn:aws:logs:%s:log-group:/aws/lambda/lights-erasure-prod" % HERE),
                  ("logs:PutLogEvents", "arn:aws:logs:%s:log-group:/aws/lambda/lights-erasure-prod:log-stream:x" % HERE)]
        for action, on in cases:
            for who in (APPLIER, ROOT_USER):
                self.assertTrue(denied(SCP, who, action, on), (who, action, on))
            self.assertFalse(denied(SCP, ADMIN, action, on), (action, on))
        self.assertTrue(denied(SCP, APPLIER, "organizations:LeaveOrganization", "arn:aws:organizations::1:account/x"))
        for action in ("lambda:CreateEventSourceMapping", "lambda:UpdateEventSourceMapping"):
            for who in (APPLIER, ROOT_USER):
                self.assertTrue(denied(SCP, who, action, "*", fn_arn=FUNCTION), (who, action))
            self.assertFalse(denied(SCP, ADMIN, action, "*", fn_arn=FUNCTION), action)
            self.assertFalse(denied(SCP, APPLIER, action, "*", fn_arn=FUNCTION.replace("prod", "stage")), action)
        for s in RCP + SCP:
            if s["exempt"]:
                self.assertEqual(s["op"], "ArnNotEquals", s["sid"])

    def test_administration_the_site_and_the_job_still_work(self):
        photos, sequences, ledger = FILES
        for who, action, on in ((WORKER, "s3:PutObject", photos + "/gear-photos/a/b"), (WORKER, "s3:DeleteObject", sequences + "/own-shows/a/b"),
                                (WORKER, "s3:PutObject", ledger + "/erasures/a.json"), (WORKER, "s3:ListBucket", photos),
                                (JOB, "s3:ListBucketVersions", photos), (JOB, "s3:DeleteObjectVersion", sequences + "/own-shows/a/b"),
                                (JOB, "s3:GetObject", ledger + "/erasures/a.json"), (JOB, "s3:PutObject", ledger + "/verified/a.json"),
                                (JOB, "secretsmanager:GetSecretValue", TOKEN),
                                (JOB, "logs:PutLogEvents", "arn:aws:logs:%s:log-group:/aws/lambda/lights-erasure-prod:log-stream:x" % HERE),
                                (SCHEDULER, "lambda:InvokeFunction", FUNCTION), (WORKER, "rekognition:DetectModerationLabels", "*"),
                                (ADMIN, "s3:PutBucketPolicy", photos), (ADMIN, "secretsmanager:PutSecretValue", TOKEN)):
            self.assertFalse(denied(RCP, who, action, on) or denied(SCP, who, action, on), (who, action, on))
        # AWS's own services too; and a caller that says nothing of itself is not taken for one.
        self.assertEqual(CODE.count("BoolIfExists = local.lights_prod_guard_not_aws"), 2)
        self.assertIn('lights_prod_guard_not_aws = { "aws:PrincipalIsAWSService" = "false" }', CODE)

    def test_staging_and_the_rest_of_the_account_are_untouched(self):
        for action, on in (("s3:GetObject", "arn:aws:s3:::lights-gear-photos-archive-%s/a" % ACCOUNT), ("s3:GetObject", "arn:aws:s3:::lights-erasures-stage-%s/a" % ACCOUNT),
                           ("secretsmanager:GetSecretValue", TOKEN.replace("prod", "stage")), ("lambda:UpdateFunctionCode", FUNCTION.replace("prod", "stage")),
                           ("iam:CreateAccessKey", IAM + ":user/lights-photos-worker-stage"), ("iam:UpdateAssumeRolePolicy", APPLIER), ("s3:CreateBucket", "arn:aws:s3:::other")):
            self.assertFalse(denied(RCP, APPLIER, action, on) or denied(SCP, APPLIER, action, on), (action, on))

    def test_it_is_on_the_constellation_account_alone_and_before_what_it_guards(self):
        self.assertIn("target_id = aws_organizations_account.constellation.id", CODE)
        self.assertEqual(CODE.count("target_id"), 1)
        for name, kind, content in (("files", "RESOURCE", "rcp"), ("job", "SERVICE", "scp")):
            self.assertRegex(CODE, r'(?s)resource "aws_organizations_policy" "lights_prod_%s" \{[^}]*type\s+= "%s_CONTROL_POLICY"\s+content\s+= jsonencode\(local\.lights_prod_guard_%s\)' % (name, kind, content))
            self.assertRegex(CODE, r"%s\s+= aws_organizations_policy\.lights_prod_%s\.id" % (name, name))
        squeezed = lambda text: re.sub(r"[ \t]+", " ", text)
        wait = "depends_on = [aws_organizations_policy_attachment.lights_prod_guard]"
        self.assertEqual((squeezed(ERASURE).count(wait), squeezed(ARCHIVES).count(wait)), (7, 2))
        # The names written out here are the names the resources get.
        for text, name in ((ARCHIVES, 'bucket = "lights-gear-photos-archive-prod-${'), (ARCHIVES, 'bucket = "lights-own-shows-archive-prod-${'),
                           (ERASURE, 'bucket   = "lights-erasures-${each.key}-${'), (ARCHIVES, 'name     = "lights-photos-worker-prod"'),
                           (ERASURE, 'k => "lights-erasure-${k}"'), (ERASURE, 'name     = "${local.lights_erasure_name[each.key]}-scheduler"'),
                           (ERASURE, 'name        = "${local.lights_erasure_name[each.key]}/access"')):
            self.assertIn(squeezed(name), squeezed(text))


if __name__ == "__main__":
    unittest.main(buffer=True)
