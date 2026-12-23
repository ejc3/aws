#!/usr/bin/env python3
"""The age the staging backup check writes, and that family-staging-alerts.tf's alarm watches that metric."""

import datetime
import importlib.util
import json
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("family_backup_age", ROOT / "scripts/family-backup-age.py")
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)
TF = (ROOT / "family-staging-alerts.tf").read_text()
NOW = datetime.datetime(2026, 1, 1, 12, 0, tzinfo=datetime.timezone.utc)


class BackupAge(unittest.TestCase):
    def said(self, **instance):
        return json.loads(check.line("example", {"DBInstances": [instance]}, NOW))

    def test_the_age_in_minutes(self):
        self.assertEqual(self.said(LatestRestorableTime=NOW - datetime.timedelta(hours=2))["BackupAgeMinutes"], 120.0)

    def test_an_instance_with_nothing_to_restore_writes_no_metric(self):
        with self.assertRaises(KeyError):
            self.said()

    def test_the_alarm_watches_what_is_written_and_counts_silence_as_stale(self):
        told = self.said(LatestRestorableTime=NOW)["_aws"]["CloudWatchMetrics"][0]
        alarm = re.search(r'resource "aws_cloudwatch_metric_alarm" "family_staging_backup" \{.*?\n\}', TF, re.S).group(0)
        self.assertRegex(alarm, f'namespace\\s+= "{told["Namespace"]}"')
        self.assertRegex(alarm, f'metric_name\\s+= "{told["Metrics"][0]["Name"]}"')
        self.assertRegex(alarm, r"dimensions\s+= \{ Instance = local\.family_staging_database \}")
        self.assertRegex(alarm, r"threshold\s+= 60\n")
        self.assertRegex(alarm, r'treat_missing_data\s+= "breaching"')


if __name__ == "__main__":
    unittest.main(buffer=True)
