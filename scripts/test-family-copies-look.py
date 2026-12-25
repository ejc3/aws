#!/usr/bin/env python3
"""scripts/family-copies-look.py against a made-up bucket and log. Offline: python3 -S -B scripts/test-family-copies-look.py"""
import contextlib
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


look = load("look", "scripts/family-copies-look.py")
NOW = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)
ROLE = "arn:aws:iam::111122223333:role/ExampleBootstrapRole"
OWN = "a" * 32


class Bucket:
    def __init__(self, objects):
        self.objects = objects

    def list_object_versions(self, Bucket, Prefix, KeyMarker=None, VersionIdMarker=None):
        assert (Bucket, Prefix) == ("family-prod-key-copies-111122223333", "copies/")
        first = 0 if KeyMarker is None else int(VersionIdMarker)
        page = [{"Key": name, "LastModified": NOW - age} for name, age in self.objects[first:first + 2]]
        rest = first + 2 < len(self.objects)
        return {"Versions": page, "IsTruncated": rest, **({"NextKeyMarker": "x", "NextVersionIdMarker": str(first + 2)} if rest else {})}


class Log:
    def __init__(self, *lines):
        self.lines = lines

    def filter_log_events(self, logGroupName, startTime, nextToken=None):
        assert logGroupName == "/family/family-prod-key-copies"
        at = lambda age: int((NOW - age).timestamp() * 1000)
        return {"events": [{"ingestionTime": at(age), "message": text if isinstance(text, str) else json.dumps(text)} for age, text in self.lines if at(age) >= startTime]}


MINUTE, HOUR = timedelta(minutes=1), timedelta(hours=1)
SET = (f"copies/g000001/set/{5:012}-{20:012}-{OWN}", 3 * HOUR)
ENTRY = (f"copies/g000001/entry/{20:012}-{23:012}-{OWN}", 2 * MINUTE)
SERVES = (f"copies/g000001/serves/{OWN}", 3 * HOUR)
PART = (f"copies/g000001/part/{5:012}-{OWN}/0001-{OWN}", 3 * HOUR)
LINE = {"at": 1, "g": 1, "n": 23, "confirmed": 23, "waiting": 0, "since": None, "setOwed": False}


class LookTests(unittest.TestCase):
    def run_it(self, objects=(PART, SET, SERVES, ENTRY), lines=((MINUTE, LINE),), more=()):
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            code = look.main(["family-prod", "--role", ROLE, *more], (Bucket(list(objects)), Log(*lines)), NOW)
        return code, said.getvalue()

    def test_a_whole_set_and_the_last_change_are_good(self):
        code, said = self.run_it()
        self.assertEqual(code, 0, said)
        self.assertIn("the newest whole set is 3.0 hours old (2026-12-30 09:00 UTC)", said)
        self.assertIn("number 23\n", said)
        self.assertTrue(said.endswith("GOOD.\n") and "NOT GOOD" not in said)
        self.assertEqual(self.run_it(more=("--after", "22"))[0], 0)
        # with nothing after the set, the set itself reaches the last number
        self.assertEqual(self.run_it((SET, SERVES), ((MINUTE, {**LINE, "n": 20, "confirmed": 20}),))[0], 0)

    def test_whatever_is_missing_is_not_good(self):
        for given, words in (
            (dict(objects=()), "no whole set"), (dict(objects=(PART, SERVES, ENTRY)), "no whole set"), (dict(objects=(SET, ENTRY)), "no whole set"),
            (dict(objects=((SET[0], 24 * HOUR), SERVES, ENTRY)), "less than a day old"), (dict(objects=(SET, SERVES)), "isn't in the bucket"),
            (dict(objects=(SET, SERVES, (ENTRY[0].replace("g000001", "g000002"), MINUTE))), "isn't in the bucket"),
            (dict(lines=((MINUTE, {**LINE, "g": 2}),)), "the service is at g000002"), (dict(lines=()), "no line"), (dict(lines=((6 * MINUTE, LINE),)), "older than 5 minutes"), (dict(lines=((MINUTE, "no answer"),)), "doesn't say"), (dict(lines=((MINUTE, {"answered": False}),)), "doesn't say"),
            (dict(lines=((MINUTE, {**LINE, "waiting": 2}),)), "still wait"), (dict(lines=((MINUTE, {**LINE, "n": 24}),)), "still wait"), (dict(more=("--after", "23")), "no change after number 23")):
            code, said = self.run_it(**given)
            self.assertEqual(code, 1, given)
            self.assertIn(words, said)
            self.assertNotIn("\nGOOD.", said)

    def test_an_older_set_beside_the_newest_and_an_older_line_change_nothing(self):
        old = (f"copies/g000001/set/{1:012}-{4:012}-{OWN}", 27 * HOUR)
        self.assertEqual(self.run_it((old, PART, SET, SERVES, ENTRY), ((3 * MINUTE, {**LINE, "waiting": 5}), (MINUTE, LINE)))[0], 0)

    def test_what_cannot_be_looked_at_is_no_all_clear(self):
        class Broken:
            def list_object_versions(self, **_):
                raise RuntimeError("no")
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            self.assertEqual(look.main(["family-prod", "--role", ROLE], (Broken(), Log()), NOW), 1)
        self.assertIn("could not be looked at (RuntimeError)", said.getvalue())

    def test_the_names_are_the_watchers(self):
        """The same names as modules/family-key-copies/watch.py knows, which come from the service."""
        known = re.search(r'KNOWN = re\.compile\(r"(.*?)"', (ROOT / "modules/family-key-copies/watch.py").read_text())[1]
        self.assertIn(r"set/\d{12}-\d{12}-|serves/)[0-9a-f]{32}", known)
        for name in (SET, ENTRY, SERVES):
            self.assertIsNotNone(look.NAME.fullmatch(name[0]))
        self.assertIsNone(look.NAME.fullmatch(PART[0]))
        self.assertIsNone(look.NAME.fullmatch(SET[0] + "x"))


if __name__ == "__main__":
    unittest.main(buffer=True)
