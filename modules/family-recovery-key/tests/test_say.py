"""scripts/family-recovery-key-say.py against a made-up AWS. Offline: python3 -S -B modules/family-recovery-key/tests/test_say.py"""
import contextlib
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
from pathlib import Path
import re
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
ALL = {**RULES, **KEY["restores"]["rules"]}
PLACES = say.places("family-stage")
APPROVAL = "0123456789abcdef" * 2
SET = lambda first, g="g000001": f"copies/{g}/set/{first:012}-{first + 5:012}-{'a' * 32}"
SESSION = "arn:aws:sts::111122223333:assumed-role/family-stage-key-copies-restore/restore-r_1"
HOUR_LATER = NOW + timedelta(hours=1)
LATER = NOW + timedelta(minutes=5)  # when an approved session began
BY_A_RULE = lambdas.Failed("AccessDeniedException")
BY_A_RULE.args = ("with an explicit deny in a service control policy",)


BY_A_RULE_OF_IAM = lambdas.Failed("AccessDenied")  # IAM's own code for it
BY_A_RULE_OF_IAM.args = ("with an explicit deny in a service control policy",)


class Aws:
    def __init__(self):
        self.said, self.on, self.wrong, self.refusal, self.events, self.broken, self.entries = {}, dict(ALL), {}, BY_A_RULE, [], None, {"entries": 0}
        self.order, self.starts, self.runs, self.settings = [], BY_A_RULE_OF_IAM, BY_A_RULE, [{"name": "containerInsights", "value": "enabled"}]
        self.objects, self.over, self.over_at, self.sets, self.broken_s3 = {}, {}, HOUR_LATER, set(), None

    # organizations
    def list_policies_for_target(self, TargetId, Filter, NextToken=None):
        assert TargetId == KEY["account"]
        names = [n for n in self.on if ("outsiders" not in n) == (Filter == "SERVICE_CONTROL_POLICY")]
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

    def update_role(self, RoleName, MaxSessionDuration):
        assert (RoleName, MaxSessionDuration) == ("family-stage-restore-keys", 3600)  # as it is already
        self.order.append("tried")
        if self.starts:
            raise self.starts

    def update_cluster_settings(self, cluster, settings):
        assert (cluster, settings) == ("family-stage-restores", self.settings)
        self.order.append("tried")
        if self.runs:
            raise self.runs

    # the bucket of the runs' records and the one of the copies
    def get_object(self, Bucket, Key, VersionId):
        assert Bucket == "family-stage-restore-records-111122223333"
        return {"Body": io.BytesIO({"first": self.objects, "second": self.over}[VersionId][Key].encode())}

    def list_object_versions(self, Bucket, Prefix, KeyMarker=None, VersionIdMarker=None):
        if self.broken_s3:
            raise self.broken_s3
        if KeyMarker is None:  # the newest first, as AWS has it, and an object whose name only begins so
            newest = [{"Key": Prefix, "VersionId": "second", "LastModified": self.over_at}] if Prefix in self.over else []
            return {"Versions": [{"Key": Prefix + "2", "VersionId": "x", "LastModified": NOW}, *newest], "DeleteMarkers": [{"Key": Prefix}], "IsTruncated": True, "NextKeyMarker": "k", "NextVersionIdMarker": "v"}
        there = {"family-stage-key-copies-111122223333": self.sets, "family-stage-restore-records-111122223333": self.objects}[Bucket]
        return {"Versions": [{"Key": Prefix, "VersionId": "first", "LastModified": NOW}] if Prefix in there else [], "IsTruncated": False}

    def read_whole(self, run, name, aws_too=True, /, **changed):
        """A run that opened this set whole, as the restore's program writes it down, and AWS's record of it."""
        self.sets.add(name)
        self.objects[f"restore-reports/{run}/opening"] = json.dumps({"v": 1, "restore": run, "purpose": "trial", "approval": APPROVAL, "atMs": 1, "commit": "0" * 40, "opened": "whole", "set": name,
                                                                         "passedOver": 0, "why": [], **changed})
        if aws_too:
            session = {"sessionIssuer": {"arn": "arn:aws:iam::111122223333:role/family-stage-key-copies-restore"}, "sourceIdentity": f"approval-{APPROVAL}", "attributes": {"creationDate": say.written(LATER)}}
            self.opened(NOW + timedelta(minutes=30), userIdentity={"arn": SESSION.replace("r_1", run), "sessionContext": session})

    def kept(self):
        return json.loads(self.said[PLACES["set"]])

    def ecs(self, given):
        found = {"clusterName": "family-stage-restores", **({} if self.settings is None else {"settings": self.settings})}
        return types.SimpleNamespace(update_cluster_settings=self.update_cluster_settings, describe_clusters=lambda clusters, include: {"clusters": [found] if (clusters, include) == (["family-stage-restores"], ["SETTINGS"]) else []},
                                     **{name: getattr(given, name) for name in lambdas.standing() if name != "describe_job_definitions"})

    def lookup_events(self, LookupAttributes, StartTime, NextToken=None):
        assert LookupAttributes == [{"AttributeKey": "ResourceName", "AttributeValue": KEY["arn"]}]
        return {"Events": [{"CloudTrailEvent": json.dumps(e)} for e in self.events]} if NextToken else {"Events": [], "NextToken": "2"}

    def opened(self, at, **changed):
        record = {"eventName": "Decrypt", "eventTime": say.written(at), "resources": [{"ARN": KEY["arn"]}], "userIdentity": {"arn": SESSION, "sessionContext": {
            "sessionIssuer": {"arn": "arn:aws:iam::111122223333:role/family-stage-key-copies-restore"}, "sourceIdentity": f"approval-{APPROVAL}", "attributes": {"creationDate": say.written(LATER)}}}}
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
        clients = {"organizations": self, "ssm": self, "logs": self, "cloudtrail": self, "s3": self, "lambda": self.functions(functions), "iam": self.iam(beside or lambdas.beside()), "kms": beside or lambdas.beside(), "sns": beside or lambdas.beside(), "events": beside or lambdas.beside(), "ecs": self.ecs(beside or lambdas.beside()), "batch": beside or lambdas.beside()}
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(out):
            code = say.main(["family-stage", *arguments], text or json.dumps({"stage": KEY}), lambda key: clients, lambda: now)
        return code, out.getvalue()

    def iam(self, given):
        def looked(**asked):
            self.order.append("checked")
            return given.list_role_policies(**asked)
        return types.SimpleNamespace(update_role=self.update_role, list_role_policies=looked, **{name: getattr(given, name) for name in ("list_attached_role_policies", "get_role", "get_role_policy")})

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
                (dict(on={}), "not on the account: family-stage-recovery-key-guard, family-stage-recovery-key-outsiders, family-stage-restores", {}),
                *((dict(on={k: v for k, v in ALL.items() if k != gone}), f"not on the account: {gone}.", {}) for gone in ALL), (dict(on={**ALL, "family-stage-restores": "{}"}), "family-stage-restores is not the reviewed one", {}),
                (dict(starts=None), "doesn't refuse yet", {}), (dict(starts=lambdas.Failed("AccessDenied")), "another reason", {}), (dict(starts=lambdas.Failed("Throttling")), "another reason", {}),
                (dict(runs=None), "doesn't refuse yet", {}), (dict(runs=lambdas.Failed("AccessDeniedException")), "another reason", {}),
                (dict(on={**ALL, "family-stage-recovery-key-outsiders": "{}"}), "not the reviewed one", {}), (dict(refusal=None), "doesn't refuse yet", {}),
                (dict(refusal=lambdas.Failed("ThrottlingException")), "another reason", {}), ({}, "not the reviewed one", dict(functions=planted)),
                ({}, "lent to somebody", dict(beside=lambdas.beside(list_grants={"Grants": [{}]})))):
            self.setUp()
            self.aws.run("rules", "on")
            vars(self.aws).update(change)
            self.unsaid(words, "rules", "on", **how)

    def test_a_rule_that_is_not_there_yet_is_named(self):
        self.unsaid("the rule on who may start a restore isn't there", "rules", "on", text=json.dumps({"stage": {**KEY, "restores": {**KEY["restores"], "rules": {}}}}))

    def test_the_rules_hold_before_the_check_and_after_it(self):
        self.aws.run("rules", "on")
        order = self.aws.order
        checked = [i for i, what in enumerate(order) if what == "checked"]
        tried = [i for i, what in enumerate(order) if what == "tried"]
        self.assertEqual(len(tried), 4)
        self.assertTrue(tried[1] < min(checked) and max(checked) < tried[2])

    def test_a_longer_session_is_said_before_anything_is_tried_on_that_role(self):
        # with the rule not there yet the try would go through and set it back, and the check after it would see nothing
        plain = lambdas.beside()
        longer = lambdas.beside(get_role=lambda RoleName: {"Role": {**plain.get_role(RoleName=RoleName)["Role"], **({"MaxSessionDuration": 43200} if RoleName == "family-stage-restore-keys" else {})}})
        for self.aws.starts in (None, BY_A_RULE_OF_IAM):
            self.aws.order.clear()
            self.unsaid("family-stage-restore-keys: its sessions may be longer", "rules", "on", beside=longer)
            self.assertNotIn("tried", self.aws.order)

    def test_a_cluster_whose_settings_do_not_show_is_not_tried(self):
        for self.aws.settings in (None, []):
            self.aws.order.clear()
            self.unsaid("cluster can't be read", "rules", "on")
            self.assertNotIn("tried", self.aws.order)

    def test_an_output_that_lacks_a_role_is_not_enough(self):
        roles = {k: v for k, v in KEY["restores"]["roles"].items() if "person" not in k}
        self.unsaid("doesn't have everything that is compared", "rules", "on", text=json.dumps({"stage": {**KEY, "restores": {**KEY["restores"], "roles": roles}}}))

    def test_an_entry_from_while_the_rules_were_off_keeps_them_from_being_said_to_be_on(self):
        self.aws.entries = {"entries": 1}
        self.unsaid("1 entries in the two tables are strange", "rules", "on")
        for entries, broken in (({"errorMessage": "x"}, True), ({"entries": 0}, True), ({}, False), (None, False), ({"entries": True}, False)):
            self.aws.entries, self.aws.broken = entries, broken
            self.unsaid("could not be looked at", "rules", "on")

    def test_off_is_said_only_once_they_are_off(self):
        self.unsaid("still on the account", "rules", "off")
        self.aws.on = dict(KEY["restores"]["rules"])  # that one may stay: with the other two off, nothing real is handed out
        self.assertEqual(self.aws.run("rules", "off")[0], 0)
        # and practice comes before there is that rule at all
        self.assertEqual(self.aws.run("rules", "off", text=json.dumps({"stage": {**KEY, "restores": {"rules": {}, "roles": {}}}}))[0], 0)
        self.assertEqual((self.aws.read("rules")["rules"], self.aws.read("rules")["since"]), ("off", None))

    def test_an_opened_copy_is_said_by_awss_record_after_the_rules(self):
        self.aws.run("rules", "on")
        self.aws.read_whole("r_1", SET(10), False)
        self.aws.opened(NOW + timedelta(minutes=30))
        self.aws.opened(NOW + timedelta(minutes=10))
        self.assertEqual(self.aws.run("opened", "#1234", "r_1", now=NOW + timedelta(hours=1))[0], 0)
        self.assertEqual(self.aws.read("opened"), {"v": 1, "environment": "stage", "account": "111122223333", "key": KEY["arn"], "opened": "2027-01-05T12:30:00Z",
                                                   "opened_in": "ejc3/aws#1234", "rules_since": "2027-01-05T12:00:00Z", "written_at": "2027-01-05T13:00:00Z", "program": "0" * 40, "loosened": []})

    def test_what_is_still_looser_stands_in_the_statement(self):
        self.aws.run("rules", "on")
        self.aws.read_whole("r_1", SET(10), False)
        self.aws.opened(NOW + timedelta(minutes=10))
        for loosened in (["a trial doesn't wait a day"], []):
            self.assertEqual(self.aws.run("opened", "#1234", "r_1", text=json.dumps({"stage": {**KEY, "loosened": loosened}}), now=NOW + timedelta(hours=1))[0], 0)
            self.assertEqual(self.aws.read("opened")["loosened"], loosened)
        self.assertNotEqual(self.aws.run("opened", "#1234", "r_1", text=json.dumps({"stage": {name: value for name, value in KEY.items() if name != "loosened"}}), now=NOW + timedelta(hours=1))[0], 0)

    def test_productions_is_read_by_the_name_that_terraform_gives_it(self):
        named = re.findall(r"^    (\w+) = try\(merge\(module\.family_recovery_key_", (ROOT / "family-recovery-key.tf").read_text(), re.M)
        self.assertEqual(named, ["stage", "prod"])
        asked = []
        say.main(["family-prod", "rules", "off"], json.dumps({"prod": KEY}), lambda key: asked.append(key) or {}, lambda: NOW)
        self.assertEqual(asked, [KEY])

    def test_a_program_that_names_no_whole_version_is_said_as_none(self):
        self.aws.run("rules", "on")
        self.aws.read_whole("r_1", SET(10), False)
        self.aws.opened(NOW + timedelta(minutes=10))
        place = "restore-reports/r_1/opening"
        whole = json.loads(self.aws.objects[place])
        for commit in ("0" * 39, "0" * 41, "main", "", None, 5, "A" * 40, "0" * 40 + "\n"):
            self.aws.objects[place] = json.dumps({**whole, "commit": commit})
            self.assertEqual(self.aws.run("opened", "#1234", "r_1", now=NOW + timedelta(hours=1))[0], 0, commit)
            self.assertIsNone(self.aws.read("opened")["program"], commit)

    def test_one_that_was_let_go_of_stays_in_the_record_for_the_oldest_list_the_watcher_takes(self):
        self.aws.run("rules", "on")
        for restore, name, now in (("r_1", SET(10), HOUR_LATER), ("r_2", SET(20), HOUR_LATER)):
            self.aws.read_whole(restore, name)
            self.assertEqual(self.aws.run("opened", "#1234", restore, now=now)[0], 0)
        for later, there in ((timedelta(days=3), True), (timedelta(days=4, hours=1), False)):
            self.aws.run("opened", "#1234", "r_2", now=HOUR_LATER + later)
            self.assertEqual(any(one == SET(10) for one, _ in self.aws.kept()["before"]), there, later)

    def test_the_set_that_was_opened_whole_is_kept_until_a_newer_one_was(self):
        self.aws.run("rules", "on")
        for restore, name, before in (("r_1", SET(10), []), ("r_2", SET(20), [[SET(10), "2027-01-05T13:00:00Z"]]), ("r_3", SET(5, "g000002"), [[SET(10), "2027-01-05T13:00:00Z"]])):
            self.aws.read_whole(restore, name)
            code, said = self.aws.run("opened", "#1234", restore, now=HOUR_LATER)
            self.assertEqual(code, 0, said)
            self.assertIn(f"The set {name} is kept", said)
            self.assertEqual(self.aws.kept()["before"], before)
        self.assertEqual((self.aws.kept()["sets"], self.aws.kept()["restores"]), ({"g000001": SET(20), "g000002": SET(5, "g000002")}, {"g000001": "r_2", "g000002": "r_3"}))
        was = self.aws.kept()["sets"]
        self.assertIn("as new or newer", self.aws.run("opened", "#1234", "r_1", now=HOUR_LATER)[1])  # said late
        self.assertEqual(self.aws.kept()["sets"], was)

    def test_a_wrong_name_in_the_record_never_wins_over_a_real_opening(self):
        self.aws.run("rules", "on")
        self.aws.read_whole("r_1", SET(10))
        high = f"copies/g000001/set/{'9' * 12}-{'9' * 12}-{'b' * 32}"
        good = {"v": 1, "at": "2027-01-05T12:30:00Z", "before": []}
        self.aws.objects["restore-reports/x_1/opening"] = json.dumps({**json.loads(self.aws.objects["restore-reports/r_1/opening"]), "restore": "x_1", "set": high})
        self.aws.objects["restore-reports/x_2/opening"] = json.dumps({**json.loads(self.aws.objects["restore-reports/r_1/opening"]), "restore": "x_2", "set": SET(50), "approval": "9" * 32})
        self.aws.sets |= {SET(50), SET(60)}
        for text in (json.dumps({**good, "sets": {"g000001": high}, "restores": {"g000001": "r_1"}}),  # no such set, and no run that says so
                     json.dumps({**good, "sets": {"g000001": high}, "restores": {"g000001": "x_1"}}),  # a run that says so, and no such set
                     json.dumps({**good, "sets": {"g000001": SET(60)}, "restores": {"g000001": "r_1"}}),  # it is there, and the run opened another
                     json.dumps({**good, "sets": {"g000001": SET(60)}, "restores": {"g000001": "never"}}), json.dumps({**good, "sets": {"g000001": SET(50)}, "restores": {"g000001": "x_2"}}),  # AWS has no record of its session
                     json.dumps({**good, "sets": {"g000001": SET(60)}}), json.dumps({**good, "sets": {"g000002": SET(60)}, "restores": {"g000002": "r_1"}}), "x", "[]", "{}", '{"sets": 5}', "null"):
            with self.subTest(record=text):
                self.aws.said[PLACES["set"]] = text
                code, said = self.aws.run("opened", "#1234", "r_1", now=HOUR_LATER)
                self.assertEqual(code, 0, said)
                self.assertEqual(self.aws.kept()["sets"], {"g000001": SET(10)})
                # the rules going on again clears it as well, and keeps what was really opened
                self.aws.said[PLACES["set"]] = text
                self.assertEqual(self.aws.run("rules", "on", now=HOUR_LATER)[0], 0)
                self.assertEqual(self.aws.kept()["sets"], {})
                self.aws.run("rules", "on")

    def test_the_first_version_of_what_a_run_wrote_counts(self):
        """It is locked. One that somebody put over it, or a marker, changes nothing."""
        place = "restore-reports/r_1/opening"
        self.aws.run("rules", "on")
        self.aws.read_whole("r_1", SET(10))
        whole = self.aws.objects[place]
        self.aws.sets.add(SET(60))
        for self.aws.over_at, over in ((HOUR_LATER, {"opened": "none"}), (HOUR_LATER, {"set": SET(60)}), (HOUR_LATER, {"approval": "x"}), (NOW, {"opened": "none"})):  # the last in the same second
            self.aws.over[place] = json.dumps({**json.loads(whole), **over})
            self.assertEqual(self.aws.run("opened", "#1234", "r_1", now=HOUR_LATER)[0], 0)
            self.assertEqual(self.aws.kept()["sets"], {"g000001": SET(10)})
            self.assertEqual(self.aws.run("rules", "on", now=HOUR_LATER)[0], 0)
            self.assertEqual(self.aws.kept()["sets"], {"g000001": SET(10)})
            self.aws.run("rules", "on")
        self.aws.objects[place], self.aws.over[place] = json.dumps({**json.loads(whole), "opened": "none"}), whole
        self.unsaid("doesn't count: none", "opened", "#1234", "r_1", which="opened", now=HOUR_LATER)

    def test_a_result_in_a_wrong_form_never_keeps_the_rules_from_being_said(self):
        for text in ("x", "5", "null", "[]", '{"why": 5}', json.dumps({"v": 1, "restore": "r_1", "approval": APPROVAL, "opened": "whole", "purpose": "trial", "set": [1], "passedOver": 0, "why": []}),
                     json.dumps({"v": 1, "restore": "r_1", "approval": APPROVAL, "opened": [], "purpose": {}, "why": [[]]})):
            self.aws.objects["restore-reports/r_1/opening"] = text
            self.aws.said[PLACES["set"]] = json.dumps({"v": 1, "at": "2027-01-05T11:00:00Z", "sets": {"g000001": SET(10)}, "restores": {"g000001": "r_1"}, "before": []})
            self.assertEqual(self.aws.run("rules", "on")[0], 0, text)
            self.assertEqual(self.aws.kept()["sets"], {}, text)

    def test_when_the_rules_go_on_again_what_was_really_opened_stays_kept(self):
        self.aws.run("rules", "on")
        self.aws.read_whole("r_1", SET(10))
        self.aws.run("opened", "#1234", "r_1", now=HOUR_LATER)
        self.assertEqual(self.aws.run("rules", "on", now=NOW + timedelta(days=12))[0], 0)
        self.assertEqual(self.aws.kept()["sets"], {"g000001": SET(10)})
        self.aws.sets.clear()  # it has ended meanwhile
        self.assertEqual(self.aws.run("rules", "on", now=NOW + timedelta(days=13))[0], 0)
        self.assertEqual(self.aws.kept()["sets"], {})
        self.aws.broken_s3 = lambdas.Failed("SlowDown")  # not known is not none
        self.aws.said[PLACES["set"]] = json.dumps({"v": 1, "at": "2027-01-05T13:00:00Z", "sets": {"g000001": SET(10)}, "restores": {"g000001": "r_1"}, "before": []})
        self.unsaid("SlowDown", "rules", "on")
        self.assertEqual(self.aws.kept()["sets"], {"g000001": SET(10)})

    def test_a_reading_that_was_not_whole_counts_for_nothing(self):
        for changed, words in (({"opened": "older", "passedOver": 1, "why": ["wrong-hash"], "set": None}, "doesn't count: older (wrong-hash)"), ({"opened": "keys-missing"}, "doesn't count: keys-missing"),
                               ({"opened": "none", "why": ["does-not-open", "part-missing"]}, "doesn't count: none (does-not-open, part-missing)"), ({"opened": "older", "why": ["entry-does-not-open", "example-secret"]}, "older (entry-does-not-open)"),
                               ({"purpose": "practice"}, "nothing real was opened"), ({"opened": "fine"}, "doesn't read"), ({"v": 2}, "doesn't read"), ({"restore": "r_2"}, "doesn't read"), ({"approval": None}, "doesn't read"),
                               ({"approval": "x"}, "doesn't read"), ({"passedOver": 1}, "doesn't read"), ({"why": ["wrong-hash"]}, "doesn't read"), ({"set": "copies/x"}, "doesn't read"), ({"set": None}, "doesn't read"), ({"why": 5}, "doesn't read"), ({"why": None}, "doesn't read"), ({"why": {}}, "doesn't read"), ({"why": [[1]]}, "doesn't read")):
            with self.subTest(changed=changed):
                self.setUp()
                self.aws.run("rules", "on")
                self.aws.read_whole("r_1", SET(10), **changed)
                code, said = self.aws.run("opened", "#1234", "r_1", now=HOUR_LATER)
                self.assertEqual(code, 1)
                self.assertIn(words, said)
                self.assertNotIn("example-secret", said)
                self.assertEqual(self.aws.read("opened"), {"v": 1, "being": "looked at"})
                self.assertEqual(self.aws.kept()["sets"], {})
        self.setUp()
        self.aws.run("rules", "on")
        self.unsaid("wrote nothing down", "opened", "#1234", "r_9", which="opened", now=HOUR_LATER)  # no such run
        self.aws.read_whole("r_1", SET(10))
        self.aws.sets.clear()
        self.unsaid("isn't among the copies", "opened", "#1234", "r_1", which="opened", now=HOUR_LATER)
        self.assertEqual(self.aws.kept()["sets"], {})
        for arguments in (("opened", "#1234"), ("opened", "#1234", "a b"), ("opened", "#1234", "../x"), ("rules", "on", "r_1"), ("opened", "#1234", "r_1", "x")):
            self.assertEqual(self.aws.run(*arguments)[0], 2, arguments)

    def test_what_is_no_opening_under_the_rules_is_not_said(self):
        later, stranger = NOW + timedelta(minutes=30), {"arn": SESSION, "sessionContext": {"sessionIssuer": {"arn": "arn:aws:iam::111122223333:role/other"}, "sourceIdentity": f"approval-{APPROVAL}", "attributes": {"creationDate": say.written(LATER)}}}
        ours = {"sessionIssuer": {"arn": "arn:aws:iam::111122223333:role/family-stage-key-copies-restore"}}
        another = {"arn": SESSION, "sessionContext": {**ours, "sourceIdentity": "approval-" + "9" * 32, "attributes": {"creationDate": say.written(LATER)}}}
        nameless = {"arn": SESSION, "sessionContext": {**ours, "attributes": {"creationDate": say.written(LATER)}}}
        # handed out while the rules were off, or nobody knows when: it doesn't show that anybody gets one under them
        older, undated = ({"arn": SESSION, "sessionContext": {**ours, "sourceIdentity": f"approval-{APPROVAL}", **more}} for more in ({"attributes": {"creationDate": say.written(NOW - timedelta(minutes=1))}}, {}))
        for at, changed in ((NOW - timedelta(minutes=1), {}), (NOW, {}), (later, {"errorCode": "AccessDenied"}), (later, {"resources": [{"ARN": KEY["arn"][:-1] + "0"}]}), (later, {"userIdentity": stranger}),
                            (later, {"userIdentity": nameless}), (later, {"userIdentity": another}), (later, {"userIdentity": {"arn": SESSION[:-1] + "2", "sessionContext": {**ours, "sourceIdentity": f"approval-{APPROVAL}", "attributes": {"creationDate": say.written(LATER)}}}}), (later, {"eventName": "GetPublicKey"}), (later, {"userIdentity": older}), (later, {"userIdentity": undated}), (NOW + timedelta(hours=2), {})):
            self.setUp()
            self.aws.run("rules", "on")
            self.aws.read_whole("r_1", SET(10), False)
            self.aws.opened(at, **changed)
            self.unsaid("no record that this run's session, from after", "opened", "#1234", "r_1", which="opened", now=NOW + timedelta(hours=1))
        self.setUp()
        self.aws.opened(later)
        self.unsaid("is missing", "opened", "#1234", "r_1", which="opened")
        self.aws.on = {}
        self.aws.run("rules", "off")
        self.unsaid("the rules are off", "opened", "#1234", "r_1", which="opened")

    def test_the_rules_are_looked_at_again_before_an_opening_is_said(self):
        self.aws.run("rules", "on")
        self.aws.opened(NOW + timedelta(minutes=30))
        self.aws.on = {}
        self.unsaid("not on the account", "opened", "#1234", "r_1", which="opened", now=NOW + timedelta(hours=1))

    def test_nothing_is_touched_for_a_question_it_does_not_understand(self):
        for arguments, text in ((("rules",), None), (("rules", "maybe"), None), (("opened", "later"), None), (("rules", "on"), "{}"), (("rules", "on"), '{"stage": null}'), (("rules", "on"), "x"),
                                (("rules", "on"), json.dumps({"stage": {**KEY, "rules": {}}}))):
            self.assertEqual(self.aws.run(*arguments, text=text)[0], 2, (arguments, text))
        self.assertEqual(self.aws.said, {})


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
