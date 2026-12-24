"""scripts/family-recovery-key-check.py against a made-up Lambda. Offline: python3 -S -B modules/family-recovery-key/tests/test_check.py"""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import re
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("check", ROOT / "scripts/family-recovery-key-check.py")
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)
FUNCTION = "family-stage-recovery-approver"
ROLES = "arn:aws:iam::111122223333:role/"


class Failed(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


CODE = "A" * 43 + "="
KEY = "arn:aws:kms:us-west-1:111122223333:key/01234567-89ab-4cde-8123-456789abcdef"
GIVEN = json.dumps({"arn": KEY, "code": {kind: CODE for kind in check.FUNCTIONS}, "public_key_pem": "x", "runner": "family-stage-restore-keys", "roles": {f"family-stage-{role}": {"trust": json.dumps({"by": role}), "policy": json.dumps({"may": role})} for role in check.ROLES}})
HERE = "us-west-1:111122223333"
TOLD = {
    "ENVIRONMENT": "stage", "ACCOUNT": "111122223333", "APPROVALS": "family-stage-recovery-approvals", "USES": "family-stage-recovery-uses", "RULES": "/family/family-stage-recovery/rules",
    "RESTORE_ROLE": f"{ROLES}family-stage-key-copies-restore", "LOG_GROUP": "/aws/lambda/family-stage-recovery-handout", "KEPT_DAYS": "365", "CLUSTER": f"arn:aws:ecs:{HERE}:cluster/family-stage-restores",
    "PRACTICE_ROLE": f"{ROLES}family-stage-recovery-practice",
    "READY": "/family/family-stage-recovery/ready", "TOPIC": f"arn:aws:sns:{HERE}:family-stage-restore-uses", "PROGRAMS": "{}", "PLACE": "{}", "KEY": "example", "EXPECTED": "off"}
SCHEDULE = {"Effect": "Allow", "Principal": {"Service": "events.amazonaws.com"}, "Action": "lambda:InvokeFunction",
            "Condition": {"ArnLike": {"AWS:SourceArn": f"arn:aws:events:{HERE}:rule/family-stage-recovery-check"}}}


def held(function=FUNCTION, **changed):
    """Every field that AWS documents for a plain Python function. Not seen on a real one yet: put the first answer from staging here."""
    return {
        "Architectures": ["arm64"], "CodeSha256": CODE, "CodeSize": 1234, "ConfigSha256": "x", "Description": "", "EphemeralStorage": {"Size": 512},
        "Environment": {"Variables": {name: TOLD[name] for name in check.SETTINGS[function.rsplit("-", 1)[1]]}},
        "FunctionArn": f"arn:aws:lambda:us-west-1:111122223333:function:{function}", "FunctionName": function, "Handler": f"{function.rsplit('-', 1)[1]}.handler",
        "LastModified": "2026-12-30T12:00:00.000+0000", "LastUpdateStatus": "Successful", "LoggingConfig": {"LogFormat": "Text", "LogGroup": f"/aws/lambda/{function}"},
        "MemorySize": 256, "PackageType": "Zip", "ResponseMetadata": {"HTTPStatusCode": 200}, "RevisionId": "x", "Role": f"{ROLES}{function}", "Runtime": "python3.13",
        "RuntimeVersionConfig": {"RuntimeVersionArn": "x"}, "SnapStart": {"ApplyOn": "None", "OptimizationStatus": "Off"}, "State": "Active", "Timeout": 30,
        "TracingConfig": {"Mode": "PassThrough"}, "Version": "$LATEST", "VpcConfig": {"SubnetIds": [], "SecurityGroupIds": [], "VpcId": ""}, **changed}


def aws(of=FUNCTION, **changed):
    """AWS's answers. `changed`: what one of the functions gives instead, and for list_functions the whole answer."""
    names = [f"family-stage-recovery-{kind}" for kind in check.FUNCTIONS]
    listed = {None: {"Functions": [{"FunctionName": "other", "Role": f"{ROLES}other"}], "NextMarker": "2"}, "2": {"Functions": [{"FunctionName": n, "Role": f"{ROLES}{n}"} for n in names]}}
    plain = {"list_versions_by_function": {"Versions": [{"Version": "$LATEST"}]}, "list_aliases": {"Aliases": []}, "list_function_url_configs": {"FunctionUrlConfigs": []},
             "list_event_source_mappings": {"EventSourceMappings": []}}

    def answers(name):
        def call(FunctionName=None, FunctionVersion=None, Marker=None):
            if name in changed and FunctionName in (of, None):
                got = changed[name]
            elif name == "list_functions":
                got = listed[Marker]
            elif name == "get_function_configuration":
                got = held(FunctionName)
            elif name == "get_policy" and FunctionName.endswith("-check"):
                got = {"Policy": json.dumps({"Statement": [SCHEDULE]})}
            else:
                got = plain.get(name, Failed("ResourceNotFoundException"))
            if isinstance(got, Exception):
                raise got
            return got
        return call

    calls = ["list_functions", "get_policy", "get_function_event_invoke_config", "get_function_configuration", *plain]
    return mock.Mock(spec=calls, **{f"{name}.side_effect": answers(name) for name in calls})


A_TASKS = {"Effect": "Allow", "Principal": {"Service": "ecs-tasks.amazonaws.com"}, "Action": "sts:AssumeRole", "Condition": {"StringEquals": {"aws:SourceAccount": "111122223333"}}}
RUNNER = {"Role": {"AssumeRolePolicyDocument": {"Statement": [A_TASKS]}, "MaxSessionDuration": 3600}}


def beside(**changed):
    """AWS's answers about the roles and the key."""
    calls = {"list_role_policies": {"PolicyNames": ["all-it-may"]}, "list_attached_role_policies": {"AttachedPolicies": []}, "list_grants": {"Grants": []},
             "get_role": lambda RoleName: RUNNER if RoleName == "family-stage-restore-keys" else {"Role": {"AssumeRolePolicyDocument": {"by": RoleName.removeprefix("family-stage-")}, "MaxSessionDuration": 3600}},
             "get_role_policy": lambda RoleName, PolicyName: {"PolicyDocument": {"may": RoleName.removeprefix("family-stage-")}}, **changed}
    return mock.Mock(spec=list(calls), **{f"{name}.{'side_effect' if isinstance(got, Exception) or callable(got) else 'return_value'}": got for name, got in calls.items()})


def run(client, *arguments, other=None):
    other = other or beside()
    with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(out):
        return check.main(arguments or ["family-stage", GIVEN], {"lambda": client, "iam": other, "kms": other}), out.getvalue()


class CheckTests(unittest.TestCase):
    def test_nothing_beside_it_is_the_only_all_clear(self):
        self.assertEqual(run(aws()), (0, "The three functions are the reviewed ones, and nothing was put in beside them.\n"))

    def test_each_thing_that_could_be_put_in_is_found(self):
        names = [f"family-stage-recovery-{kind}" for kind in check.FUNCTIONS]
        second = {"Functions": [{"FunctionName": "planted", "Role": f"{ROLES}{FUNCTION}"}, *({"FunctionName": n, "Role": f"{ROLES}{n}"} for n in names)]}
        for changed, words in (
                ({"list_functions": second}, "planted"), ({"get_policy": {"Policy": "{}"}}, "allowed to call it"),
                ({"list_versions_by_function": {"Versions": [{"Version": "$LATEST"}, {"Version": "1"}]}}, "versions: $LATEST, 1"),
                ({"list_aliases": {"Aliases": [{}]}}, "an alias"), ({"list_function_url_configs": {"FunctionUrlConfigs": [{}]}}, "a web address"),
                ({"list_event_source_mappings": {"EventSourceMappings": [{}]}}, "in front of it"),
                ({"get_function_event_invoke_config": {}}, "sent somewhere"), ({"get_function_configuration": held(Layers=[{}])}, "a layer"),
                ({"get_function_configuration": held(CodeSha256="B" * 43 + "=")}, "code is not the reviewed one"),
                ({"get_function_configuration": held(Handler="other.handler")}, "reviewed ones: Handler"),
                ({"get_function_configuration": held(LoggingConfig={"LogFormat": "Text", "LogGroup": "/example"})}, "reviewed ones: LoggingConfig"),
                ({"get_function_configuration": held(LoggingConfig={"LogFormat": "JSON", "ApplicationLogLevel": "FATAL", "LogGroup": f"/aws/lambda/{FUNCTION}"})},
                 "reviewed ones: LoggingConfig"),
                ({"get_function_configuration": held(LoggingConfig={"LogFormat": "Text", "SystemLogLevel": "WARN", "LogGroup": f"/aws/lambda/{FUNCTION}"})},
                 "reviewed ones: LoggingConfig"),
                ({"get_function_configuration": held(CapacityProviderConfig={"x": "y"})}, "reviewed ones: CapacityProviderConfig"),
                ({"get_function_configuration": held(VpcConfig={"VpcId": "vpc-example"})}, "reviewed ones: VpcConfig"),
                ({"get_function_configuration": held(DeadLetterConfig={"TargetArn": "x"}, SomethingNew="x")}, "reviewed ones: DeadLetterConfig"),
                ({"get_function_configuration": held(Environment={"Variables": {"TABLE": "x"}})}, "reviewed ones: Environment")):
            code, said = run(aws(**changed))
            self.assertEqual(code, 1, words)
            self.assertIn(words, said)

    def test_an_idle_function_is_clear_and_one_that_changes_is_not_checked(self):
        self.assertEqual(run(aws(get_function_configuration=held(State="Inactive", StateReason="x", StateReasonCode="Idle")))[0], 0)
        for changed in ({"State": "Pending"}, {"State": "Failed"}, {"LastUpdateStatus": "InProgress"}, {"LastUpdateStatus": None}):
            code, said = run(aws(get_function_configuration=held(**changed)))
            self.assertEqual(code, 1)
            self.assertIn("NOT CHECKED", said)

    def test_what_aws_adds_one_day_is_named_and_lifts_no_rule(self):
        code, said = run(aws(get_function_configuration=held(SomethingNew="x")))
        self.assertEqual(code, 1)
        self.assertIn("doesn't know: SomethingNew", said)
        code, said = run(aws(get_function_configuration=held(LoggingConfig={"LogFormat": "Text", "LogGroup": f"/aws/lambda/{FUNCTION}", "New": "x"})))
        self.assertIn("doesn't know: LoggingConfig.New", said)
        self.assertNotIn("Take the rules off", said)

    def test_what_it_could_not_look_at_is_no_all_clear(self):
        for name in ("list_functions", "get_policy", "list_versions_by_function", "list_aliases", "list_function_url_configs", "list_event_source_mappings",
                     "get_function_event_invoke_config", "get_function_configuration"):
            code, said = run(aws(**{name: Failed("AccessDeniedException")}))
            self.assertEqual(code, 1, name)
            self.assertIn("NOT CHECKED", said)
        self.assertEqual(run(aws(list_functions={"Functions": []}))[0], 1)
        for arguments in (("family-other", GIVEN), ("family-stage",), ("family-stage", ""), ("family-stage", "null"), ("family-stage", CODE), ("family-stage", json.dumps({"arn": KEY, "code": {"approver": CODE}}))):
            self.assertEqual(run(aws(), *arguments)[0], 2)

    def test_each_of_the_three_is_looked_at(self):
        for kind in check.FUNCTIONS:
            name = f"family-stage-recovery-{kind}"
            code, said = run(aws(of=name, get_function_configuration=held(name, CodeSha256="B" * 43 + "=")))
            self.assertEqual((code, f"FOUND: {kind}: its code is not the reviewed one" in said), (1, True))
        for key in ("RESTORE_ROLE", "TOPIC", "RULES", "ENVIRONMENT"):
            name = "family-stage-recovery-handout"
            code, said = run(aws(of=name, get_function_configuration=held(name, Environment={"Variables": {**held(name)["Environment"]["Variables"], key: "x"}})))
            self.assertIn("handout: its settings are not the reviewed ones: Environment", said, key)

    def test_a_right_that_was_given_to_a_role_or_on_the_key_is_found(self):
        for changed, words in (({"list_role_policies": {"PolicyNames": ["all-it-may", "more"]}}, "family-stage-key-copies-restore: has another policy"), ({"list_role_policies": {"PolicyNames": []}}, "has another policy"),
                               ({"list_role_policies": {"PolicyNames": ["all-it-may"], "IsTruncated": True}}, "has another policy"),
                               ({"list_attached_role_policies": {"AttachedPolicies": [{"PolicyName": "x"}]}}, "family-stage-recovery-key-end: has another policy"), ({"list_grants": {"Grants": [{}]}}, "the key: is lent to somebody"),
                               ({"get_role": {"Role": {"AssumeRolePolicyDocument": {"by": "x", "Statement": []}, "MaxSessionDuration": 3600}}}, "family-stage-recovery-approver: may be taken by others"),
                               ({"get_role_policy": {"PolicyDocument": {"may": "x"}}}, "family-stage-recovery-practice: may do something else"),
                               ({"get_role": lambda RoleName: {"Role": {"AssumeRolePolicyDocument": {"by": RoleName.removeprefix("family-stage-")}, "MaxSessionDuration": 43200}} if RoleName != "family-stage-restore-keys" else RUNNER},
                                "family-stage-recovery-approver: its sessions may be longer")):
            code, said = run(aws(), other=beside(**changed))
            self.assertEqual(code, 1)
            self.assertIn(words, said)
        for name in ("list_role_policies", "list_attached_role_policies", "list_grants", "get_role", "get_role_policy"):
            self.assertIn("NOT CHECKED", run(aws(), other=beside(**{name: Failed("AccessDeniedException")}))[1])

    def test_a_runner_s_role_that_somebody_else_may_take_is_found(self):
        plain = beside().get_role
        for trust in ([], [A_TASKS, {**A_TASKS, "Principal": {"AWS": "arn:aws:iam::111122223333:root"}}], [{**A_TASKS, "Principal": "*"}], [{**A_TASKS, "Action": "sts:*"}],
                      [{k: v for k, v in A_TASKS.items() if k != "Condition"}], [{**A_TASKS, "Condition": {"StringEquals": {"aws:SourceAccount": "444455556666"}}}]):
            role = lambda RoleName: {"Role": {"AssumeRolePolicyDocument": {"Statement": trust}}} if RoleName == "family-stage-restore-keys" else plain(RoleName)
            code, said = run(aws(), other=beside(get_role=role))
            self.assertEqual(code, 1)
            self.assertIn("family-stage-restore-keys: may be taken by others than the container service", said)

    def test_the_hourly_look_is_called_by_its_schedule_alone(self):
        for policy in ([SCHEDULE, SCHEDULE], [], [{**SCHEDULE, "Principal": "*"}], [{**SCHEDULE, "Condition": {}}]):
            code, said = run(aws(of="family-stage-recovery-check", get_policy={"Policy": json.dumps({"Statement": policy})}))
            self.assertIn("check: somebody besides its schedule", said)

    def test_the_settings_are_the_modules(self):
        main = (ROOT / "modules/family-recovery-key/main.tf").read_text()
        given = {name: set(re.findall(r"^ +([A-Z_]+)\s+= ", part, re.M)) for name, part in (
            ("shared", re.search(r"\n  settings = \{(.*?)\n  \}", main, re.S)[1]), ("handout", re.search(r"settings = merge\(local\.settings, \{(.*?)\n      \}\)", main, re.S)[1]),
            ("check", re.search(r'"check\.py".*?settings = \{(.*?)\n      \}', main, re.S)[1]))}
        self.assertEqual({"approver": given["shared"], "handout": given["shared"] | given["handout"], "check": given["check"]}, check.SETTINGS)
        self.assertIn('name     = "all-it-may"', main)
        self.assertEqual(len(re.findall(r"^    \w+\s+= local\.\w+_policy$", main, re.M)), len(check.ROLES))
        for line in ('handler          = "${each.key}.handler"', 'runtime          = "python3.13"', "log_days = 365"):
            self.assertIn(line, main)


if __name__ == "__main__":
    unittest.main(verbosity=2)
