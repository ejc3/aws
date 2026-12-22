#!/usr/bin/env python3
"""Offline checks for the trial copy of issue #1212 (costume-copy-trial.tf, scripts/costume-copy-trial.py): its roles
reach the trial's buckets only, and its report says no when S3 leaves something out. S3 is a small stand-in here."""

from datetime import datetime, timedelta, timezone
import csv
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
    "source": {"not": "costume-copy-trial-source-not-1", "deny": "costume-copy-trial-source-deny-1"},
    "copy": {"not": "costume-copy-trial-copy-not-2", "deny": "costume-copy-trial-copy-deny-2"},
    "admin": {"source": "arn:aws:iam::111111111111:role/admin", "copy": "arn:aws:iam::222222222222:role/admin"},
    "replication": {"not": "replication-not", "deny": "replication-deny"},
}


class S3:
    """Versioned buckets, live replication and the batch job, as far as the script uses them. `faults` are what the
    real S3 might do: leave out the markers of its own expiry, let holdem/ cross, or give a copy a new date."""

    def __init__(self, faults=()):
        self.buckets, self.versioning, self.rules, self.faults, self.n = {}, {}, {}, faults, 0
        self.work, self.status, self.reports = {}, {}, {}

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

    def _live(self, bucket, row):
        config = self.rules.get(bucket)
        if not config:
            return
        way = "not" if "Not" in config["Rules"][0]["Filter"] else "deny"
        if row["key"].startswith("holdem/") and "holdem" not in self.faults:
            self.status[(bucket, row["key"])] = "none" if way == "not" else "FAILED"
            return
        target = config["Rules"][0]["Destination"]["Bucket"].split(":::")[1]
        at = row["at"] + timedelta(days=1) if "dates" in self.faults else row["at"]
        self._add(target, row["key"], row["body"], row["marker"], row["id"], at)
        # Newest by date, as S3 orders versions, whatever order they came in.
        self.buckets[target].sort(key=lambda r: r["at"])

    def put_object(self, Bucket, Key, Body):
        if Bucket == CONF["work"]:
            self.work[Key] = Body
            return {"ETag": '"e"'}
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
        return {"Contents": [{"Key": k} for k in self.reports if k.startswith(Prefix)]}

    def get_object(self, Bucket, Key, VersionId=None):
        if Bucket == CONF["work"]:
            body = self.reports[Key]
        else:
            body = next(r["body"] for r in self.buckets[Bucket] if (r["key"], r["id"]) == (Key, VersionId))
        return {"Body": type("Body", (), {"iter_chunks": lambda _s, _n: [body], "read": lambda _s: body})()}

    def create_job(self, Manifest, Report, **_):
        lines = []
        for bucket, key, vid in csv.reader(io.StringIO(self.work[Manifest["Location"]["ObjectArn"].split("/", 1)[1]].decode())):
            row = next(r for r in self.buckets[bucket] if (r["key"], r["id"]) == (urllib.parse.unquote(key), vid))
            left_out = "expiry" in self.faults and row["marker"] and row["key"].startswith("expire/")
            if not left_out:
                self._live(bucket, row)
            lines.append([bucket, key, vid, "failed" if left_out else "succeeded", "NotEligible" if left_out else "", "200", ""])
        out = io.StringIO()
        csv.writer(out).writerows(lines)
        self.reports[f"{Report['Prefix']}/job-J/results/1.csv"] = out.getvalue().encode()
        return {"JobId": "J"}

    def describe_job(self, **_):
        return {"Job": {"Status": "Complete"}}

    def expire(self, bucket):
        for key in {r["key"] for r in self.buckets[bucket] if r["key"].startswith("expire/")}:
            self._add(bucket, key, b"", True)


def run(way, *faults):
    s3 = S3(faults)
    s3.versioning[CONF["copy"][way]] = "Enabled"
    trial.fill(s3, CONF["source"][way], many=501, large=2)
    s3.expire(CONF["source"][way])
    return trial.copy(s3, CONF, way)


class TheReport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        trial.LARGE_BYTES, trial.MANY_BYTES = 100, 20

    def no(self, report):
        return [q for q, yes in report["answers"].items() if not yes]

    def test_a_copy_that_keeps_everything_is_all_yes_in_both_ways(self):
        for way, marked in (("not", "none"), ("deny", "FAILED")):
            report = run(way)
            self.assertEqual(self.no(report), [], report["first"]["samples"][:3])
            self.assertEqual(report["a new file under holdem/ is marked"], marked)
            # Every kind of version was really there.
            self.assertEqual(len(report["first"]["kinds"]), 5)

    def test_an_expired_clip_that_shows_up_again_is_said(self):
        report = run("not", "expiry")
        self.assertEqual(self.no(report), ["delete markers made by S3's own expiry came across", "a plain read finds the same files on both sides"])
        self.assertEqual([key for key, _ in report["found on one side only"]], [f"expire/clip-{i}" for i in range(5)])
        self.assertEqual(report["jobs"]["first"]["tasks"]["failed NotEligible"], 5)

    def test_a_file_under_holdem_that_crosses_is_said(self):
        self.assertIn("nothing under holdem/ crossed", self.no(run("not", "holdem")))

    def test_a_copy_with_a_new_date_is_said(self):
        self.assertIn("every file kept its version id, date and content", self.no(run("deny", "dates")))

    def test_a_kind_that_was_never_there_is_not_a_yes(self):
        none = trial.compare([], [])
        said = trial.answers(none, none, {"source": [], "copy": [], "changes_arrived": True, "excluded_later": []}, True)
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

    def test_no_role_reaches_past_the_trials_buckets(self):
        resources = re.findall(r"Resource\s*= (.+)", TF)
        self.assertGreaterEqual(len(resources), 14)
        for r in resources:
            self.assertRegex(r, r"costume_copy_trial|each\.value\.arn|^\"\*\" \}")
        # "*" only where S3 takes nothing narrower: making a job, which acts as the batch role.
        self.assertEqual(re.findall(r"Action = (\[[^\]]*\]), Resource = \"\*\"", TF), ['["s3:CreateJob", "s3:DescribeJob"]'])
        self.assertNotRegex(TF, r'aws_iam_role_policy_attachment|managed_policy_arns|"s3:\*"\s*\n\s*Resource\s*=\s*"\*"')

    def test_only_administration_and_s3_take_the_roles(self):
        self.assertEqual(sorted(re.findall(r"Principal = (\{.+\})", TF)), sorted([
            '{ Service = "s3.amazonaws.com" }', '{ Service = "batchoperations.s3.amazonaws.com" }',
            '{ AWS = "arn:aws:iam::${local.constellation_account_id}:role/OrganizationAccountAccessRole" }',
            '{ AWS = "arn:aws:iam::${local.dolphin_account_id}:role/OrganizationAccountAccessRole" }',
            "{ AWS = aws_iam_role.costume_copy_trial_replication[each.key].arn }"]))


if __name__ == "__main__":
    unittest.main()
