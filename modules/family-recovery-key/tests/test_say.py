"""scripts/family-recovery-key-say.py against a made-up AWS. Offline: python3 -S -B modules/family-recovery-key/tests/test_say.py"""
import contextlib
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
from pathlib import Path
import types
import unittest

ROOT = Path(__file__).resolve().parents[3]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


say, lambdas = load("say", "scripts/family-recovery-key-say.py"), load("lambdas", "modules/family-recovery-key/tests/test_check.py")
NOW = datetime(2027, 1, 5, 12, tzinfo=timezone.utc)
RULES = {"family-stage-recovery-key-guard": '{"Statement": [1]}', "family-stage-recovery-key-outsiders": '{"Statement": [2]}'}
KEY = {**json.loads(lambdas.GIVEN), "account": "111122223333", "admin_role": "arn:aws:iam::111122223333:role/example", "rules": RULES}
PLACES = say.places("family-stage")
LATER = NOW + timedelta(minutes=5)  # when an approved session began
BY_A_RULE = lambdas.Failed("AccessDeniedException")
BY_A_RULE.args = ("with an explicit deny in a service control policy",)


class Aws:
    def __init__(self):
        self.said, self.on, self.wrong, self.refusal, self.events, self.broken, self.entries = {}, dict(RULES), {}, BY_A_RULE, [], None, {"entries": 0}
        self.order = []

    # organizations
    def list_policies_for_target(self, TargetId, Filter, NextToken=None):
        assert TargetId == KEY["account"]
        names = [n for n in self.on if ("guard" in n) == (Filter == "SERVICE_CONTROL_POLICY")]
        return {"Policies": [{"Id": n, "Name": n} for n in names]} if NextToken else {"Policies": [{"Id": "x", "Name": "FullAWSAccess"}], "NextToken": "2"}

    def describe_policy(self, PolicyId):
        self.order.append("looked")
        return {"Policy": {"Content": self.on[PolicyId]}}

    # the account of the copies
    def put_parameter(self, Name, Type, Overwrite, Value):
        assert Type == "String" and Overwrite
        self.order.append(f"put {Name}")
        self.said[Name] = Value

    def get_parameter(self, Name):
        if Name not in self.said:
            raise lambdas.Failed("ParameterNotFound")
        return {"Parameter": {"Value": self.said[Name]}}

    def put_retention_policy(self, **asked):
        if self.refusal:
            raise self.refusal

    def lookup_events(self, LookupAttributes, StartTime, NextToken=None):
        assert LookupAttributes == [{"AttributeKey": "EventName", "AttributeValue": "Decrypt"}]
        return {"Events": [{"CloudTrailEvent": json.dumps(e)} for e in self.events]} if NextToken else {"Events": [], "NextToken": "2"}

    def opened(self, at, **changed):
        record = {"eventTime": say.written(at), "resources": [{"ARN": KEY["arn"]}], "userIdentity": {"sessionContext": {
            "sessionIssuer": {"arn": "arn:aws:iam::111122223333:role/family-stage-key-copies-restore"}, "sourceIdentity": "approval-0123", "attributes": {"creationDate": say.written(LATER)}}}}
        self.events.append({**record, **changed})

    def functions(self, changed=None):
        """Lambda: the three functions, and what the check function says of the tables."""
        made = changed or lambdas.aws()
        client = types.SimpleNamespace(**{name: getattr(made, name) for name in ("list_functions", "get_policy", "list_versions_by_function", "list_aliases", "list_function_url_configs",
                                                                                "list_event_source_mappings", "get_function_event_invoke_config", "get_function_configuration", "get_function_concurrency")})
        client.invoke = self.invoke
        return client

    def invoke(self, FunctionName, Payload):
        assert FunctionName == "family-stage-recovery-check"
        self.order.append("tables")
        self.tables_after = json.loads(Payload)["tables_after"]
        return {"Payload": io.BytesIO(json.dumps(self.entries).encode()), **({"FunctionError": "Unhandled"} if self.broken else {})}

    def run(self, *arguments, text=None, now=NOW, functions=None, beside=None):
        clients = {"organizations": self, "ssm": self, "logs": self, "cloudtrail": self, "lambda": self.functions(functions), "iam": beside or lambdas.beside(), "kms": beside or lambdas.beside(), "sns": beside or lambdas.beside(), "events": beside or lambdas.beside(), "ecs": beside or lambdas.beside(), "batch": beside or lambdas.beside()}
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(out):
            code = say.main(["family-stage", *arguments], text or json.dumps({"stage": KEY}), lambda key: clients, lambda: now)
        return code, out.getvalue()

    def read(self, which):
        return json.loads(self.said[PLACES[which]])


class SayTests(unittest.TestCase):
    def setUp(self):
        self.aws = Aws()

    def unsaid(self, words, *arguments, which="rules", **how):
        code, said = self.aws.run(*arguments, **how)
        self.assertEqual(code, 1, said)
        self.assertIn(words, said)
        self.assertEqual(self.aws.read(which), {"v": 1, "being": "looked at"})

    def test_the_rules_are_said_to_be_on_from_the_moment_they_were_seen_to_hold(self):
        self.assertEqual(self.aws.run("rules", "on")[0], 0)
        self.assertEqual(self.aws.read("rules"), {"v": 1, "environment": "stage", "account": "111122223333", "key": KEY["arn"], "rules": "on",
                                                  "since": "2027-01-05T12:00:00Z", "written_at": "2027-01-05T12:00:00Z"})
        self.assertLess(self.aws.order.index(f"put {PLACES['rules']}"), self.aws.order.index("looked"))  # unreadable before the first look
        self.assertEqual(self.aws.read("opened"), {"v": 1, "being": "looked at"})
        self.assertEqual(self.aws.tables_after, int(NOW.timestamp()))
        # and both functions read it
        settings = {"RULES": PLACES["rules"], "ENVIRONMENT": "stage", "ACCOUNT": "111122223333", "KEY": KEY["arn"]}
        self.assertEqual(say.look.statement(self.aws, settings, NOW.timestamp()), ("on", []))

    def test_whatever_is_not_as_it_has_to_be_leaves_nothing_said(self):
        self.aws.run("rules", "on")
        planted = lambdas.aws(get_function_configuration=lambdas.held(CodeSha256="B" * 43 + "="))
        for change, words, how in (
                (dict(on={}), "not both on the account", {}), (dict(on={"family-stage-recovery-key-guard": RULES["family-stage-recovery-key-guard"]}), "not both on the account", {}),
                (dict(on={**RULES, "family-stage-recovery-key-outsiders": "{}"}), "not the reviewed one", {}), (dict(refusal=None), "doesn't refuse yet", {}),
                (dict(refusal=lambdas.Failed("ThrottlingException")), "another reason", {}), ({}, "not the reviewed one", dict(functions=planted)),
                ({}, "lent to somebody", dict(beside=lambdas.beside(list_grants={"Grants": [{}]})))):
            self.setUp()
            self.aws.run("rules", "on")
            vars(self.aws).update(change)
            self.unsaid(words, "rules", "on", **how)

    def test_an_entry_from_while_the_rules_were_off_keeps_them_from_being_said_to_be_on(self):
        self.aws.entries = {"entries": 1}
        self.unsaid("1 entries in the two tables are strange", "rules", "on")
        for entries, broken in (({"errorMessage": "x"}, True), ({"entries": 0}, True), ({}, False), (None, False), ({"entries": True}, False)):
            self.aws.entries, self.aws.broken = entries, broken
            self.unsaid("could not be looked at", "rules", "on")

    def test_off_is_said_only_once_they_are_off(self):
        self.unsaid("still on the account", "rules", "off")
        self.aws.on = {}
        self.assertEqual(self.aws.run("rules", "off")[0], 0)
        self.assertEqual((self.aws.read("rules")["rules"], self.aws.read("rules")["since"]), ("off", None))

    def test_an_opened_copy_is_said_by_awss_record_after_the_rules(self):
        self.aws.run("rules", "on")
        self.aws.opened(NOW + timedelta(minutes=30))
        self.aws.opened(NOW + timedelta(minutes=10))
        self.assertEqual(self.aws.run("opened", "#1234", now=NOW + timedelta(hours=1))[0], 0)
        self.assertEqual(self.aws.read("opened"), {"v": 1, "environment": "stage", "account": "111122223333", "key": KEY["arn"], "opened": "2027-01-05T12:30:00Z",
                                                   "opened_in": "ejc3/aws#1234", "rules_since": "2027-01-05T12:00:00Z", "written_at": "2027-01-05T13:00:00Z"})

    def test_what_is_no_opening_under_the_rules_is_not_said(self):
        later, stranger = NOW + timedelta(minutes=30), {"sessionContext": {"sessionIssuer": {"arn": "arn:aws:iam::111122223333:role/other"}, "sourceIdentity": "approval-0123", "attributes": {"creationDate": say.written(LATER)}}}
        ours = {"sessionIssuer": {"arn": "arn:aws:iam::111122223333:role/family-stage-key-copies-restore"}}
        nameless = {"sessionContext": {**ours, "attributes": {"creationDate": say.written(LATER)}}}
        # handed out while the rules were off, or nobody knows when: it doesn't show that anybody gets one under them
        older, undated = ({"sessionContext": {**ours, "sourceIdentity": "approval-0123", **more}} for more in ({"attributes": {"creationDate": say.written(NOW - timedelta(minutes=1))}}, {}))
        for at, changed in ((NOW - timedelta(minutes=1), {}), (NOW, {}), (later, {"errorCode": "AccessDenied"}), (later, {"resources": [{"ARN": KEY["arn"][:-1] + "0"}]}), (later, {"userIdentity": stranger}),
                            (later, {"userIdentity": nameless}), (later, {"userIdentity": older}), (later, {"userIdentity": undated}), (NOW + timedelta(hours=2), {})):
            self.setUp()
            self.aws.run("rules", "on")
            self.aws.opened(at, **changed)
            self.unsaid("no record that a session from after", "opened", "#1234", which="opened", now=NOW + timedelta(hours=1))
        self.setUp()
        self.aws.opened(later)
        self.unsaid("is missing", "opened", "#1234", which="opened")
        self.aws.on = {}
        self.aws.run("rules", "off")
        self.unsaid("the rules are off", "opened", "#1234", which="opened")

    def test_the_rules_are_looked_at_again_before_an_opening_is_said(self):
        self.aws.run("rules", "on")
        self.aws.opened(NOW + timedelta(minutes=30))
        self.aws.on = {}
        self.unsaid("not both on the account", "opened", "#1234", which="opened", now=NOW + timedelta(hours=1))

    def test_nothing_is_touched_for_a_question_it_does_not_understand(self):
        for arguments, text in ((("rules",), None), (("rules", "maybe"), None), (("opened", "later"), None), (("rules", "on"), "{}"), (("rules", "on"), '{"stage": null}'), (("rules", "on"), "x"),
                                (("rules", "on"), json.dumps({"stage": {**KEY, "rules": {}}}))):
            self.assertEqual(self.aws.run(*arguments, text=text)[0], 2, (arguments, text))
        self.assertEqual(self.aws.said, {})


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
