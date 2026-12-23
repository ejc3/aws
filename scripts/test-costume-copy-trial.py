#!/usr/bin/env python3
"""Offline checks for the trial copy of issue #1212 (costume-copy-trial.tf, scripts/costume-copy-trial.py): its roles
reach the trial's buckets only, and its report says no when S3 leaves something out. S3 is a small stand-in here."""

from datetime import datetime, timedelta, timezone
import csv
import hashlib
import importlib.util
import io
from pathlib import Path
import re
import unittest
import urllib.parse

ROOT = Path(__file__).resolve().parent.parent
TF = re.sub(r"(?m)^\s*#.*\n", "", (ROOT / "costume-copy-trial.tf").read_text())
spec = importlib.util.spec_from_file_location("trial", ROOT / "scripts/costume-copy-trial.py")
trial = importlib.util.module_from_spec(spec)
spec.loader.exec_module(trial)

CONF = {
    "region": "us-west-1", "account": "111111111111", "work": "costume-copy-trial-work-1", "batch": "batch",
    "source": {"not": "costume-copy-trial-source-not-1", "prefixes": "costume-copy-trial-source-prefixes-1"},
    "copy": {"not": "costume-copy-trial-copy-not-2", "prefixes": "costume-copy-trial-copy-prefixes-2"},
    "admin": {"source": "arn:aws:iam::111111111111:role/admin", "copy": "arn:aws:iam::222222222222:role/admin"},
    "replication": {"not": "replication-not", "prefixes": "replication-prefixes"},
}

# What each statement in the file allows (or, for the two on s3:*, denies) and on what, with the spaces taken out.
EXPECTED = [
    ('"iam:PassRole"',
     'concat([aws_iam_role.costume_copy_trial_batch.arn],[forrinaws_iam_role.costume_copy_trial_replication:r.arn])'),
    ('"s3:*"',
     '"arn:aws:s3:::${local.costume_copy_trial.source.prefixes}/holdem/*"'),
    ('"s3:*"',
     '[forbin[local.costume_copy_trial.source.prefixes,local.costume_copy_trial.copy.prefixes]:"arn:aws:s3:::${b}/holdem/*"]'),
    ('"s3:InitiateReplication"',
     '[forainlocal.costume_copy_trial_source_arns:"${a}/*"]'),
    ('"s3:ListBucket"',
     '"arn:aws:s3:::${local.costume_copy_trial.work}"'),
    ('"s3:PutObject"',
     '"arn:aws:s3:::${local.costume_copy_trial.work}/reports/*"'),
    ('"s3:CreateJob"',
     '"*"'),
    ('"s3:DescribeJob"',
     '"arn:aws:s3:${var.aws_region}:${local.constellation_account_id}:job/*"'),
    ('["s3:GetObject","s3:GetObjectVersion","s3:PutObject","s3:DeleteObject","s3:DeleteObjectVersion"]',
     '[forainlocal.costume_copy_trial_source_arns:"${a}/*"]'),
    ('["s3:GetObject","s3:GetObjectVersion"]',
     '"arn:aws:s3:::${local.costume_copy_trial.work}/lists/*"'),
    ('["s3:GetObject","s3:GetObjectVersion"]',
     '[forainlocal.costume_copy_trial_copy_arns:"${a}/*"]'),
    ('["s3:GetObject","s3:PutObject"]',
     '"arn:aws:s3:::${local.costume_copy_trial.work}/*"'),
    ('["s3:GetObjectVersionForReplication","s3:GetObjectVersionAcl","s3:GetObjectVersionTagging"]',
     '"arn:aws:s3:::${local.costume_copy_trial.source[each.key]}/*"'),
    ('["s3:GetReplicationConfiguration","s3:ListBucket"]',
     '"arn:aws:s3:::${local.costume_copy_trial.source[each.key]}"'),
    ('["s3:ListBucket","s3:ListBucketVersions","s3:GetBucketVersioning","s3:PutBucketVersioning","s3:GetReplicationConfiguration","s3:PutReplicationConfiguration"]',
     'local.costume_copy_trial_source_arns'),
    ('["s3:ListBucket","s3:ListBucketVersions"]',
     'local.costume_copy_trial_copy_arns'),
    ('["s3:ReplicateObject","s3:ReplicateDelete","s3:ReplicateTags"]',
     '"${each.value.arn}/*"'),
    ('["s3:ReplicateObject","s3:ReplicateDelete","s3:ReplicateTags"]',
     '"arn:aws:s3:::${local.costume_copy_trial.copy[each.key]}/*"'),
]


class S3:
    """Versioned buckets, live replication and the batch job, as far as the script uses them. `faults` are what the
    real S3 might do: leave out the markers of its own expiry, let holdem/ cross, or give a copy a new date."""

    def __init__(self, faults=()):
        self.buckets, self.versioning, self.rules, self.faults, self.n = {}, {}, {}, faults, 0
        self.work, self.status, self.reports, self.jobs = {}, {}, {}, 0

    # The three clients in one, and the paginators.
    def get(self, _name):
        return self

    def get_paginator(self, name):
        return type("Pages", (), {"paginate": lambda _s, **kw: [getattr(self, name)(**kw)]})()

    def _add(self, bucket, key, body, marker, vid=None, at=None):
        self.n += 1
        rows = self.buckets.setdefault(bucket, [])
        vid = vid or (f"v{self.n:06}" if self.versioning.get(bucket) == "Enabled" else "null")
        rows[:] = [r for r in rows if (r["key"], r["id"]) != (key, vid)]
        row = {"key": key, "id": vid, "body": body, "marker": marker, "n": self.n,
               "at": at or datetime(2026, 12, 1, tzinfo=timezone.utc) + timedelta(seconds=self.n)}
        rows.append(row)
        return row

    def _live(self, bucket, row, listed=False):
        config = self.rules.get(bucket)
        if not config:
            return
        filters = [r["Filter"] for r in config["Rules"]]
        matches = any(row["key"].startswith(f["Prefix"]) if "Prefix" in f else not row["key"].startswith(f["Not"]["Prefix"]) for f in filters)
        matches = matches or "marked" in self.faults
        crosses = "listed" in self.faults if listed else "markers" in self.faults if row["marker"] else "holdem" in self.faults
        if not matches and not crosses:
            self.status[(bucket, row["key"])] = "none"
            return
        if row["key"].startswith("holdem/") and not crosses:  # a rule covers it, and the role is refused
            self.status[(bucket, row["key"])] = "FAILED"
            return
        target = config["Rules"][0]["Destination"]["Bucket"].split(":::")[1]
        late = "dates" in self.faults if listed else "late" in self.faults and row["body"] == b"late"
        at = row["at"] + timedelta(days=1) if late else row["at"]
        self._add(target, row["key"], row["body"], row["marker"], row["id"], at)
        # Newest by date, as S3 orders versions, whatever order they came in.
        self.buckets[target].sort(key=lambda r: r["at"])

    def put_object(self, Bucket, Key, Body):
        if Bucket == CONF["work"]:
            self.work[Key] = Body
            return {"ETag": f'"{hashlib.md5(Body).hexdigest()}"'}
        row = self._add(Bucket, Key, Body, False)
        self._live(Bucket, row)
        return {} if row["id"] == "null" else {"VersionId": row["id"]}

    def delete_object(self, Bucket, Key, VersionId=None):
        if VersionId:
            self.buckets[Bucket] = [r for r in self.buckets[Bucket] if (r["key"], r["id"]) != (Key, VersionId)]
            return {}
        row = self._add(Bucket, Key, b"", True)
        self._live(Bucket, row)
        return {"VersionId": row["id"]}

    def put_bucket_versioning(self, Bucket, VersioningConfiguration):
        self.versioning[Bucket] = VersioningConfiguration["Status"]

    def get_bucket_versioning(self, Bucket):
        return {"Status": self.versioning.get(Bucket)}

    def put_bucket_replication(self, Bucket, ReplicationConfiguration):
        self.rules[Bucket] = ReplicationConfiguration

    def head_object(self, Bucket, Key):
        said = self.status.get((Bucket, Key), "COMPLETED")
        return {} if said == "none" else {"ReplicationStatus": said}

    def list_object_versions(self, Bucket, MaxKeys=None):
        rows, newest = self.buckets.get(Bucket, []), {}
        for r in rows:
            newest[r["key"]] = r
        out = {"Versions": [], "DeleteMarkers": []}
        for r in rows:
            row = {"Key": r["key"], "VersionId": r["id"], "IsLatest": newest[r["key"]] is r, "LastModified": r["at"]}
            out["DeleteMarkers" if r["marker"] else "Versions"].append(row if r["marker"] else {**row, "Size": len(r["body"])})
        return out

    def list_objects_v2(self, Bucket, Prefix):
        return {"Contents": [{"Key": k} for k in [*self.reports, *self.work] if k.startswith(Prefix)]}

    def get_object(self, Bucket, Key, VersionId=None):
        if Bucket == CONF["work"]:
            body = self.reports[Key]
        else:
            body = next(r["body"] for r in self.buckets[Bucket] if (r["key"], r["id"]) == (Key, VersionId))
        return {"Body": type("Body", (), {"iter_chunks": lambda _s, _n: [body], "read": lambda _s: body})()}

    def create_job(self, Manifest, Report, **_):
        lines, listed = [], self.work[Manifest["Location"]["ObjectArn"].split("/", 1)[1]]
        if Manifest["Location"]["ETag"] != hashlib.md5(listed).hexdigest():
            raise RuntimeError("the list's ETag does not match")
        self.jobs += 1
        for bucket, key, vid in csv.reader(io.StringIO(listed.decode())):
            row = next(r for r in self.buckets[bucket] if (r["key"], r["id"]) == (urllib.parse.unquote(key), vid))
            left_out = "expiry" in self.faults and row["marker"] and row["key"].startswith("expire/")
            left_out |= row["key"].startswith("holdem/") and "listed" not in self.faults
            if not left_out:
                self._live(bucket, row, listed=True)
            if self.jobs == 2 and "refuses-again" in self.faults:
                left_out = True
            lines.append([bucket, key, vid, "failed" if left_out else "succeeded", "NotEligible" if left_out else "", "200", ""])
        out = io.StringIO()
        csv.writer(out).writerows(lines)
        self.reports[f"{Report['Prefix']}/job-J/results/1.csv"] = out.getvalue().encode()
        if self.jobs == 2 and "retry" in self.faults:  # the retry makes an older version the newest
            rows = self.buckets[self.rules[bucket]["Rules"][0]["Destination"]["Bucket"].split(":::")[1]]
            rows.append(rows.pop(next(i for i, r in enumerate(rows) if r["key"] == "rooms/BACK.json")))
        return {"JobId": "J"}

    def describe_job(self, **_):
        return {"Job": {"Status": "Complete"}}

    def expire(self, bucket):
        for key in {r["key"] for r in self.buckets[bucket] if r["key"].startswith("expire/")}:
            self._add(bucket, key, b"", True)


def run(way, *faults):
    s3 = S3(faults)
    s3.versioning[CONF["copy"][way]] = "Enabled"
    trial.fill(lambda: s3, CONF["work"], way, CONF["source"][way], many=501, large=2)
    s3.expire(CONF["source"][way])
    return trial.copy(s3, CONF, way)


class TheReport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        trial.LARGE_BYTES, trial.MANY_BYTES, trial.SPREAD, trial.SETTLE = 100, 20, 0, 0

    def no(self, report):
        return [q for q, yes in report["answers"].items() if not yes]

    def test_a_copy_that_keeps_everything_is_all_yes_in_both_ways(self):
        for way in ("not", "prefixes"):
            report = run(way)
            self.assertEqual(self.no(report), [], report["first"]["samples"][:3])
            self.assertEqual(report["a new file under holdem/ is marked"], "none")
            # Every kind of version was really there.
            self.assertEqual(len(report["first"]["kinds"]), 5)

    def test_an_expired_clip_that_shows_up_again_is_said(self):
        report = run("not", "expiry")
        self.assertEqual(self.no(report), [
            "delete markers made by S3's own expiry came across", "the newest version of every file is the same on both sides",
            "after changes made during the copy, both sides are the same again"])
        self.assertEqual(sorted({row[0] for row in report["found on one side only"]}), [f"expire/clip-{i}" for i in range(5)])
        self.assertEqual(report["jobs"]["first"]["tasks"]["failed NotEligible"], 5)

    def test_anything_under_holdem_that_crosses_is_said(self):
        question = "nothing under holdem/ crossed, whether changed, deleted or named in a list"
        for fault in ("holdem", "markers", "listed"):
            with self.subTest(fault):
                self.assertEqual(self.no(run("not", fault))[0], question)

    def test_a_file_that_a_rule_covers_and_the_role_is_refused_is_said(self):
        self.assertEqual(self.no(run("prefixes", "marked")), ["a new file under holdem/ is left unmarked, so that S3 still cleans up there"])

    def test_the_named_prefixes_cover_all_that_fill_writes_but_holdem(self):
        s3 = S3()
        trial.fill(lambda: s3, CONF["work"], "x", "b", many=501, large=2)
        left = {r["key"] for r in s3.buckets["b"] if not r["key"].startswith(tuple(trial.PREFIXES))}
        self.assertEqual(left, {"holdem/rooms/A.json", "holdem/x"})

    def test_a_retry_that_makes_another_version_the_newest_is_said(self):
        self.assertIn("running the copy again copied the same again, and changed nothing", self.no(run("prefixes", "retry")))

    def test_a_retry_that_copied_nothing_is_no_yes(self):
        self.assertEqual(self.no(run("not", "refuses-again")), ["running the copy again copied the same again, and changed nothing"])

    def test_a_job_that_reports_fewer_tasks_than_asked_is_no_yes(self):
        self.assertTrue(trial.all_said({"asked": 2, "tasks": {"failed A": 1, "failed B": 1}}, ["failed A", "failed B"]))
        self.assertFalse(trial.all_said({"asked": 3, "tasks": {"failed A": 2}}, ["failed A"]))
        self.assertFalse(trial.all_said({"asked": 2, "tasks": {"failed A": 1, "succeeded": 1}}, ["failed A"]))

    def test_two_markers_in_the_other_order_are_seen(self):
        row = lambda vid, latest: {"key": "k", "id": vid, "latest": latest, "marker": True}
        self.assertNotEqual(trial.newest([row("1", False), row("2", True)]), trial.newest([row("1", True), row("2", False)]))

    def test_a_fill_that_stopped_begins_again_and_is_not_ready_before(self):
        s3, bucket = S3(), CONF["source"]["not"]
        put, count = s3.put_object, []

        def breaks(**k):
            count.append(1)
            if len(count) == 60:
                raise ConnectionError("cut")
            return put(**k)
        s3.put_object = breaks
        with self.assertRaises(ConnectionError):
            trial.fill(lambda: s3, CONF["work"], "not", bucket, many=501, large=2)
        s3.expire(bucket)
        self.assertFalse(trial.filled(s3, CONF["work"], "not"))
        self.assertIsNone(trial.copy(s3, CONF, "not"))
        self.assertEqual(trial.fill(lambda: s3, CONF["work"], "not", bucket, many=501, large=2), "filled")
        self.assertEqual(trial.fill(lambda: s3, CONF["work"], "not", bucket, many=501, large=2), "was filled already")

    def test_a_fill_that_made_the_wrong_versions_says_so(self):
        s3 = S3()
        change = s3.put_bucket_versioning
        s3.put_bucket_versioning = lambda Bucket, VersioningConfiguration: change(Bucket, VersioningConfiguration)
        s3.get_bucket_versioning = lambda Bucket: {"Status": s3.versioning.get(Bucket)}
        add = s3._add
        s3._add = lambda bucket, key, body, marker, vid=None, at=None: add(bucket, key, body, marker, "late" if marker and key == "null-id/marker" else vid, at)
        with self.assertRaises(SystemExit):
            trial.fill(lambda: s3, CONF["work"], "not", "b", many=501, large=2)

    def test_a_late_change_that_arrives_wrong_is_said(self):
        self.assertEqual(self.no(run("prefixes", "late")), ["after changes made during the copy, both sides are the same again"])

    def test_a_mark_that_never_comes_loses_no_answer(self):
        s3, wait = S3(), trial.wait
        s3.versioning[CONF["copy"]["prefixes"]] = "Enabled"
        trial.fill(lambda: s3, CONF["work"], "prefixes", CONF["source"]["prefixes"], many=501, large=2)
        s3.expire(CONF["source"]["prefixes"])

        def never(what, look, every=10, guard=0):
            if what.startswith("what S3 says"):
                raise TimeoutError(what)
            return wait(what, look, every)
        trial.wait = never
        try:
            report = trial.copy(s3, CONF, "prefixes")
        finally:
            trial.wait = wait
        self.assertEqual(self.no(report), ["a new file under holdem/ is left unmarked, so that S3 still cleans up there"])
        self.assertIn("PENDING", report["a new file under holdem/ is marked"])
        self.assertIn(b'"answers"', s3.work["trial-prefixes.json"])

    def test_the_clients_are_made_on_a_machine_that_just_started(self):
        source = (ROOT / "scripts/costume-copy-trial.py").read_text()
        self.assertIn('self.made, self.at = boto3, conf, {}, float("-inf")', source)

    def test_a_copy_with_a_new_date_is_said(self):
        self.assertIn("every file kept its version id, date and content", self.no(run("prefixes", "dates")))

    def test_a_kind_that_was_never_there_is_not_a_yes(self):
        nothing = {"asked": 0, "tasks": {}}
        none, same = trial.compare([], []), {"source": [], "copy": []}
        said = trial.answers(none, none, {"first": same, "last": same, "holdem_job": nothing, "retry_job": nothing, "first_job": nothing, "holdem_mark": "none", "retry_changed_nothing": True,
                                          "late_arrived": True, "deleted_for_good": []})
        self.assertFalse(said["nothing under holdem/ crossed, whether changed, deleted or named in a list"])
        self.assertFalse(said["files with the id null came across"])

    def test_the_list_names_every_key_and_nothing_under_holdem(self):
        rows = [{"key": k, "id": "v"} for k in ('a b+c%20d&é,"q".json', "holdem", "holdem-other/x", "other/holdem/x", "HOLDEM/x", "holdem/x")]
        listed = [urllib.parse.unquote(r[1]) for r in csv.reader(io.StringIO(trial.manifest("b", rows).decode()))]
        self.assertEqual(listed, [r["key"] for r in rows[:-1]])

    def test_other_buckets_are_refused(self):
        import contextlib, json, tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".json") as f, contextlib.redirect_stderr(io.StringIO()):
            json.dump({**CONF, "source": {"not": "example-real-bucket"}}, f)
            f.flush()
            self.assertEqual(trial.main([f.name, "ready"]), 2)


class TheRoles(unittest.TestCase):
    def test_every_bucket_the_trial_makes_or_names_is_the_trials(self):
        self.assertEqual(set(re.findall(r'"(costume-copy-trial-(?:source|copy|work)[^"]*)"', TF)), {
            "costume-copy-trial-source-${w}-${local.constellation_account_id}", "costume-copy-trial-copy-${w}-${local.dolphin_account_id}",
            "costume-copy-trial-work-${local.constellation_account_id}"})
        # Nothing here names a bucket another file owns.
        self.assertNotRegex(TF, r"aws_s3_bucket\.(?!costume_copy_trial)")

    def test_every_statement_is_one_of_these(self):
        # All of them, as they are written: a wider one, or one more, fails here.
        text = re.sub(r"\s+", "", TF)
        found = sorted(re.findall(r'(?:Action|NotAction)=((?:\[[^\]]*\])|"[^"]*"),?(?:Not)?Resource=(\[.*?\](?=[,}])|concat\(.*?\]\)|"[^"]*"|[\w.]+)', text))
        self.assertEqual(found, sorted(EXPECTED))
        # Every statement that allows or denies anything is in that list, or is who may take a role.
        self.assertEqual(len(re.findall(r'Effect="', text)), len(EXPECTED) + text.count('"sts:AssumeRole"'))
        self.assertNotRegex(text, r"NotAction|NotResource|NotPrincipal|aws_iam_role_policy_attachment|managed_policy_arns")

    def test_only_administration_and_s3_take_the_roles(self):
        self.assertEqual(sorted(re.findall(r"Principal = (\{.+\})", TF)), sorted([
            '{ Service = "s3.amazonaws.com" }', '{ Service = "batchoperations.s3.amazonaws.com" }',
            '{ AWS = "arn:aws:iam::${local.constellation_account_id}:role/OrganizationAccountAccessRole" }',
            '{ AWS = "arn:aws:iam::${local.dolphin_account_id}:role/OrganizationAccountAccessRole" }',
            "{ AWS = aws_iam_role.costume_copy_trial_replication[each.key].arn }"]))


if __name__ == "__main__":
    unittest.main(buffer=True)
