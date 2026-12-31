#!/usr/bin/env python3
"""lights-erasure.tf: a person's deletion leaves nothing in Lights' archives by day 30. The site's key may list one account's
or one house's prefix and add a record, and nothing more; the job alone (with administration) removes versions, reads no
photo and writes to no archive; a record is created once and never replaced; nothing in the ledger's erasures/ expires by a
rule; the job's code is the reviewed file; its signing key goes only to its own site's container; and every way it can fail
silently has an alarm."""
import hashlib
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "lights-erasure.tf").read_text()
FILES = {p.name: p.read_text() for p in ROOT.glob("*.tf")}


def code(text):
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


def block(kind, name="lights_erasure", text=TF):
    m = re.search(r'^%s "%s" \{\n.*?^\}\n' % (re.escape(kind), re.escape(name)), code(text) + "\n", re.M | re.S)
    assert m, (kind, name)
    return m.group()


def statements(policy):
    """Each statement of a jsonencode'd policy, by its Sid."""
    return {m.group(1): s for s in re.split(r"\n      \{\n", policy)[1:] if (m := re.search(r'Sid\s+= "(\w+)"', s))}


def actions(statement):
    return sorted(re.findall(r'"([a-z0-9]+:\w+)"', re.search(r"Action\s+= (\[.*?\]|\".*?\")", statement, re.S).group(1)))


class SiteKeyTests(unittest.TestCase):
    def test_it_lists_one_prefix_and_adds_a_record_and_nothing_more(self):
        got = statements(block('resource "aws_iam_user_policy"', "lights_erasure_worker"))
        self.assertEqual({k: actions(v) for k, v in got.items()}, {
            "ListOneAccountsPhotos": ["s3:ListBucket"],
            "ListOneHousesSequences": ["s3:ListBucket"],
            "AddAnErasureRecord": ["s3:PutObject"],
        })
        # The prefix must name one and end in a slash: never the list of whose there are.
        self.assertIn('StringLike = { "s3:prefix" = "${local.lights_gear_photos_prefix}?*/" }', got["ListOneAccountsPhotos"])
        self.assertIn('StringLike = { "s3:prefix" = "${local.lights_own_shows_prefix}?*/" }', got["ListOneHousesSequences"])
        self.assertIn('Resource = "${aws_s3_bucket.lights_erasure[each.key].arn}/erasures/*"', got["AddAnErasureRecord"])

    def test_no_other_policy_lets_the_site_near_a_version(self):
        for name, text in FILES.items():
            if name.startswith("lights-") and name != "lights-erasure.tf":
                for m in re.finditer(r'^data "aws_iam_policy_document" "\w+" \{\n.*?^\}', code(text), re.M | re.S):
                    self.assertNotIn("ObjectVersion", m.group(), name)

    def test_the_signing_key_goes_only_to_its_own_sites_container(self):
        readers = sorted((n, k) for n, t in FILES.items() for k in re.findall(r"local\.lights_erasure_secrets(\S*?)[,)\s]", code(t)))
        self.assertEqual(readers, [("lights-prod.tf", '["prod"]'), ("lights-vision.tf", '["stage"]')])
        holders = sorted(n for n, t in FILES.items() if "tls_private_key.lights_erasure" in code(t))
        self.assertEqual(holders, ["lights-erasure.tf"])
        self.assertEqual(code(TF).count("private_key_pem"), 1)
        env = re.search(r"environment \{(.*?)\n  \}", block('resource "aws_lambda_function"'), re.S).group(1)
        self.assertNotIn("private", env)
        self.assertNotIn("SIGNING", env)


class JobTests(unittest.TestCase):
    def test_it_can_do_exactly_this(self):
        got = statements(block('resource "aws_iam_role_policy"'))
        self.assertEqual({k: actions(v) for k, v in got.items()}, {
            "ListOneAccountsPhotoVersions": ["s3:ListBucketVersions"],
            "ListOneHousesSequenceVersions": ["s3:ListBucketVersions"],
            "RemoveVersionsOfPhotosAndSequences": ["s3:DeleteObjectVersion"],
            "ListTheRecords": ["s3:ListBucket"],
            "ListARecordsVersions": ["s3:ListBucketVersions"],
            "ReadARecordAndRemoveItWhenDone": ["s3:DeleteObjectVersion", "s3:GetObject"],
            "NoteWhatWasVerified": ["s3:PutObject"],
            "ReadItsOwnAccessToken": ["secretsmanager:GetSecretValue"],
            "WriteOwnLogs": ["logs:CreateLogStream", "logs:PutLogEvents"],
        })
        removes = got["RemoveVersionsOfPhotosAndSequences"]
        self.assertIn('"${each.value.photos.arn}/${local.lights_gear_photos_prefix}*"', removes)
        self.assertIn('"${each.value.own.arn}/${local.lights_own_shows_prefix}*"', removes)
        # It reads no photo and no sequence, and writes to neither archive.
        for sid in ("ReadARecordAndRemoveItWhenDone", "NoteWhatWasVerified"):
            self.assertNotIn("each.value.", got[sid])

    def test_the_archives_let_it_remove_versions_and_change_no_rule(self):
        for name, bucket, site in (
            ("lights-gear-photos.tf", "lights_gear_photos_archive", "stage"),
            ("lights-own-shows.tf", "lights_own_shows_archive", "stage"),
            ("lights-prod-archives.tf", "lights_prod_archives", "prod"),
        ):
            got = statements(block('resource "aws_s3_bucket_policy"', bucket, FILES[name]))
            versions, rules = got["OnlyAdministrationAndTheErasureJobRemoveVersions"], got["OnlyAdministrationChangesTheRules"]
            self.assertEqual(actions(versions), ["s3:DeleteObjectVersion"])
            self.assertEqual(re.findall(r"aws_iam_role\.\S+", versions), ['aws_iam_role.lights_erasure["%s"].arn])' % site])
            self.assertNotIn("lights_erasure", rules)
            self.assertIn("s3:PutBucketVersioning", rules)
            self.assertIn("s3:PutLifecycleConfiguration", rules)

    def test_its_code_is_the_reviewed_file_and_no_ci_role_updates_it(self):
        builds = re.findall(r'(\w+) = \{ file = "([^"]+)", sha256 = "([0-9a-f]{64})" \}', TF)
        self.assertEqual([b[:2] for b in builds], [("claims", "lights-erasure/index.mjs"), ("before", "lights-erasure/before-claims/index.mjs")])
        self.assertEqual({f for _, f, _ in builds}, {str(p.relative_to(ROOT)) for p in (ROOT / "lights-erasure").rglob("*") if p.is_file()})
        for _, file, want in builds:
            self.assertEqual(hashlib.sha256((ROOT / file).read_bytes()).hexdigest(), want, file)
        fn = block('resource "aws_lambda_function"')
        for part in ("filename         = %s.output_path", "source_code_hash = %s.output_base64sha256"):
            self.assertIn(part % "data.archive_file.lights_erasure[local.lights_erasure_build[each.key]]", fn)
        # Keeping the old output_path for the "before" build keeps production's filename unchanged while its switch is off.
        self.assertIn(
            'output_path      = each.key == "before" ? "${path.module}/.terraform/lights-erasure.zip" : "${path.module}/.terraform/lights-erasure-${each.key}.zip"',
            block('data "archive_file"'),
        )
        # A site gets the build that knows of claims together with its rights on them, and its own bucket's name.
        self.assertIn('contains(keys(local.lights_owners_sites), k) ? "claims" : "before"', TF)
        self.assertIn('for k, bucket in local.lights_owners_sites : "ERASURE_CLAIMS_BUCKET" => bucket if k == each.key', fn)
        # Looking or removing is said outright, and the job runs with nothing else.
        self.assertRegex(fn, r'ERASURE_DRY_RUN\s+= each\.value\.dry_run \? "1" : "0"')
        for _, file, _ in builds:
            self.assertIn('if (v !== "0" && v !== "1") throw', (ROOT / file).read_text())
        self.assertNotIn("ignore_changes", fn)
        for name, text in FILES.items():
            for m in re.finditer(r'"lambda:UpdateFunctionCode".*', code(text)):
                self.assertNotIn("lights_erasure", m.group(), name)

    def test_only_administration_and_its_own_job_read_its_token(self):
        pol = block('resource "aws_secretsmanager_secret_policy"', "lights_erasure_access")
        self.assertIn("for_each   = local.lights_erasure_sites", pol)
        self.assertEqual(re.findall(r'"(secretsmanager:\w+)"', pol), ["secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue"])
        self.assertRegex(pol, r'Effect\s+= "Deny"\s+Principal = "\*"')
        self.assertIn('ArnNotLike = { "aws:PrincipalArn" = concat(local.lights_gear_photos_archive_admins, [aws_iam_role.lights_erasure[each.key].arn]) }', pol)
        # The value is written only once the policy stands.
        self.assertIn("depends_on = [aws_secretsmanager_secret_policy.lights_erasure_access]",
                      block('resource "aws_secretsmanager_secret_version"', "lights_erasure_access"))

    def test_the_first_run_finds_what_it_needs(self):
        self.assertIn("depends_on = [aws_iam_role_policy.lights_erasure_scheduler, aws_secretsmanager_secret_version.lights_erasure_access]",
                      block('resource "aws_scheduler_schedule"'))

    def test_nothing_retries_or_opens_it(self):
        self.assertIn("maximum_retry_attempts       = 0", block('resource "aws_lambda_function_event_invoke_config"'))
        for kind in ("aws_lambda_function_url", "aws_lambda_permission"):
            self.assertNotIn('resource "%s"' % kind, TF)


class SiteTests(unittest.TestCase):
    """Two sites, and nothing of one named by the other."""

    def test_each_site_has_its_own_archives_user_and_address(self):
        sites = re.search(r"lights_erasure_sites = \{\n(.*?)\n  \}\n", TF, re.S).group(1)
        got = {m.group(1): dict(re.findall(r"(\w+)\s+= (.+)", m.group(2))) for m in re.finditer(r"    (\w+) = \{\n(.*?)\n    \}", sites, re.S)}
        self.assertEqual(sorted(got), ["prod", "stage"])
        for field in ("site", "photos", "own", "user", "health"):
            self.assertNotEqual(got["prod"][field], got["stage"][field], field)
        for field in ("photos", "own", "user"):
            self.assertIn("lights_prod_archives", got["prod"][field])
            self.assertNotIn("prod", got["stage"][field])
        self.assertIn("lights_prod_hostname", got["prod"]["health"])

    def test_each_job_may_ask_its_own_site_and_no_other(self):
        askers = sorted((n, k) for n, t in FILES.items() for k in re.findall(r'cloudflare_zero_trust_access_policy\.lights_erasure\["(\w+)"\]', code(t)))
        self.assertEqual(askers, [("constellation-stage-smoke.tf", "stage"), ("lights-prod.tf", "prod")])
        # And no reference in another form (a splat, a loop) says it again.
        self.assertEqual(sum(code(t).count("cloudflare_zero_trust_access_policy.lights_erasure") for t in FILES.values()), 2)


class LedgerTests(unittest.TestCase):
    def test_a_record_is_created_once_and_removed_by_the_job_alone(self):
        got = statements(block('resource "aws_s3_bucket_policy"'))
        once = got["RecordsAreCreatedOnceAndNeverReplaced"]
        self.assertEqual(actions(once), ["s3:PutObject"])
        self.assertIn('Condition = { Null = { "s3:if-none-match" = "true" } }', once)
        self.assertEqual(actions(got["OnlyTheJobAndAdministrationDelete"]), ["s3:DeleteObject", "s3:DeleteObjectVersion"])
        self.assertNotIn("lights_erasure[each.key].arn]", got["OnlyAdministrationChangesTheRules"])

    def test_no_rule_expires_a_record(self):
        lc = block('resource "aws_s3_bucket_lifecycle_configuration"')
        expiring = [r for r in lc.split("  rule {")[1:] if re.search(r"^\s+expiration \{", r, re.M)]
        self.assertEqual(len(expiring), 1)
        self.assertIn('prefix = "verified/"', expiring[0])

    def test_versioned_private_and_kept(self):
        self.assertIn("prevent_destroy = true", block('resource "aws_s3_bucket"'))
        self.assertIn('status = "Enabled"', block('resource "aws_s3_bucket_versioning"'))
        pab = block('resource "aws_s3_bucket_public_access_block"')
        for k in ("block_public_acls", "block_public_policy", "ignore_public_acls", "restrict_public_buckets"):
            self.assertRegex(pab, r"%s\s+= true" % k)


class PlaceTests(unittest.TestCase):
    def test_every_aws_resource_is_in_the_archives_account(self):
        found = re.findall(r'^resource "(aws_\w+)" "(\w+)" \{\n(.*?)^\}', code(TF), re.M | re.S)
        self.assertGreaterEqual(len(found), 18)
        for kind, name, body in found:
            self.assertRegex(body, r"(?m)^  provider\s+= aws\.constellation$", "%s.%s" % (kind, name))
        self.assertNotRegex(TF, r"\b\d{12}\b")

    def test_every_silent_failure_has_an_alarm(self):
        table = re.search(r"lights_erasure_alarms = \{\n(.*?)\n  \}", TF, re.S).group(1)
        got = {m.group(1): m.group(2) for m in re.finditer(r'metric = "(\w+)".*?missing = "(\w+)"', table)}
        self.assertEqual(got, {"Late": "notBreaching", "OwedLate": "notBreaching", "Refused": "notBreaching",
                               "Braked": "notBreaching", "SiteUnread": "notBreaching", "Runs": "breaching"})
        printed = (ROOT / "lights-erasure/index.mjs").read_text()
        for metric in got:
            self.assertRegex(printed, r"\b%s:" % metric)
        for name in ("lights_erasure", "lights_erasure_errors"):
            self.assertIn("alarm_actions       = [data.aws_sns_topic.constellation_alerts.arn]", block('resource "aws_cloudwatch_metric_alarm"', name))


if __name__ == "__main__":
    unittest.main(buffer=True)
