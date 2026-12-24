#!/usr/bin/env python3
"""What the test inbox lets in (filter.py): Family's own mail, proved, and nothing else."""
import contextlib
import copy
import importlib.util
import io
import os
import unittest
from pathlib import Path
from unittest import mock

spec = importlib.util.spec_from_file_location("inbox_filter", Path(__file__).parents[1] / "filter.py")
inbox = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inbox)

SENDER = "sign-in@family-mail.example.com"
FROM = f"Family <{SENDER}>"
GOOD = {
    "mail": {"headersTruncated": False, "headers": [{"name": "From", "value": FROM}], "commonHeaders": {"from": [FROM], "subject": "12345678"}},
    "receipt": {"dmarcVerdict": {"status": "PASS"}, "virusVerdict": {"status": "PASS"}},
}


def answer(ses):
    out = io.StringIO()
    with mock.patch.dict(os.environ, {"SENDER": SENDER}), contextlib.redirect_stdout(out):
        said = inbox.handler({"Records": [{"ses": ses}]})
    return said["disposition"], out.getvalue()


def changed(change):
    ses = copy.deepcopy(GOOD)
    change(ses)
    return ses


class FilterTests(unittest.TestCase):
    def test_family_s_own_mail_goes_on(self):
        self.assertEqual(answer(GOOD), ("CONTINUE", "kept\n"))

    def test_anything_else_stops(self):
        def sender(*lines):
            def change(ses):
                ses["mail"]["commonHeaders"]["from"] = list(lines)
                ses["mail"]["headers"] = [{"name": "From", "value": line} for line in lines]
            return change

        def verdict(name, status):
            return lambda ses: ses["receipt"].update({name: {"status": status}})

        other = "Somebody <somebody@example.org>"
        for what, change in {
            "another sender": sender(other),
            "Family's name, another address": sender(f'"{SENDER}" <somebody@example.org>'),
            "Family's domain, another address": sender("Family <else@family-mail.example.com>"),
            "two addresses in the line": sender(f"{FROM}, {other}"),
            "two From lines": sender(FROM, FROM),
            "a second From line that the summary leaves out": lambda ses: ses["mail"]["headers"].append({"name": "FROM", "value": other}),
            "no From line": sender(),
            **{f"DMARC {s}": verdict("dmarcVerdict", s) for s in ("FAIL", "GRAY", "PROCESSING_FAILED", "pass", "")},
            "a virus": verdict("virusVerdict", "FAIL"),
            "no DMARC answer": lambda ses: ses["receipt"].pop("dmarcVerdict"),
            **{f"headers cut off: {v!r}": (lambda v: lambda ses: ses["mail"].update(headersTruncated=v))(v) for v in (True, "true", None)},
            "nothing says whether headers were cut off": lambda ses: ses["mail"].pop("headersTruncated"),
            "no headers": lambda ses: ses["mail"].pop("headers"),
        }.items():
            with self.subTest(what):
                self.assertEqual(answer(changed(change))[0], "STOP_RULE_SET")

    def test_a_mistake_stops_it_and_says_nothing_of_the_message(self):
        said, log = answer(changed(lambda ses: ses["mail"].pop("commonHeaders")))
        self.assertEqual(said, "STOP_RULE_SET")
        self.assertEqual(log, "stopped: could not read the message (KeyError)\n")
        for event in ({}, {"Records": []}, {"Records": [{"ses": GOOD}, {"ses": GOOD}]}, None):
            with mock.patch.dict(os.environ, {"SENDER": SENDER}), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(inbox.handler(event), {"disposition": "STOP_RULE_SET"})
        with mock.patch.dict(os.environ, clear=True), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(inbox.handler({"Records": [{"ses": GOOD}]}), {"disposition": "STOP_RULE_SET"})
        self.assertNotIn("12345678", answer(GOOD)[1])


if __name__ == "__main__":
    unittest.main()
