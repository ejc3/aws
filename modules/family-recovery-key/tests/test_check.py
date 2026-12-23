"""scripts/family-recovery-key-check.py against a made-up Lambda. Offline: python3 -S -B modules/family-recovery-key/tests/test_check.py"""
import contextlib
import importlib.util
import io
from pathlib import Path
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("check", ROOT / "scripts/family-recovery-key-check.py")
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)
FUNCTION, ROLE = "family-stage-recovery-approver", "arn:aws:iam::111122223333:role/family-stage-recovery-approver"


class Failed(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


CODE = "A" * 43 + "="


def held(**changed):
    """Every field that AWS documents for a plain Python function. Not seen on a real one yet: put the first answer from staging here."""
    return {
        "Architectures": ["arm64"], "CodeSha256": CODE, "CodeSize": 1234, "ConfigSha256": "x", "Description": "", "EphemeralStorage": {"Size": 512},
        "Environment": {"Variables": {"TABLE": "family-stage-recovery-approvals", "RESTORE_ROLE": "arn:aws:iam::111122223333:role/family-stage-key-copies-restore"}},
        "FunctionArn": f"arn:aws:lambda:us-west-1:111122223333:function:{FUNCTION}", "FunctionName": FUNCTION, "Handler": "approver.handler",
        "LastModified": "2026-12-30T12:00:00.000+0000", "LastUpdateStatus": "Successful", "LoggingConfig": {"LogFormat": "Text", "LogGroup": f"/aws/lambda/{FUNCTION}"},
        "MemorySize": 256, "PackageType": "Zip", "ResponseMetadata": {"HTTPStatusCode": 200}, "RevisionId": "x", "Role": ROLE, "Runtime": "python3.13",
        "RuntimeVersionConfig": {"RuntimeVersionArn": "x"}, "SnapStart": {"ApplyOn": "None", "OptimizationStatus": "Off"}, "State": "Active", "Timeout": 30,
        "TracingConfig": {"Mode": "PassThrough"}, "Version": "$LATEST", "VpcConfig": {"SubnetIds": [], "SecurityGroupIds": [], "VpcId": ""}, **changed}


def aws(**changed):
    none = Failed("ResourceNotFoundException")
    calls = {
        "list_functions": [{"Functions": [{"FunctionName": "other", "Role": "arn:aws:iam::111122223333:role/other"}], "NextMarker": "2"},
                           {"Functions": [{"FunctionName": FUNCTION, "Role": ROLE}]}],
        "get_policy": none, "list_versions_by_function": [{"Versions": [{"Version": "$LATEST"}]}], "list_aliases": [{"Aliases": []}],
        "list_function_url_configs": [{"FunctionUrlConfigs": []}], "list_event_source_mappings": [{"EventSourceMappings": []}],
        "get_function_event_invoke_config": none, "get_function_configuration": [held()], **changed}
    return mock.Mock(spec=list(calls), **{f"{name}.side_effect": answer for name, answer in calls.items()})


def run(client, *arguments):
    with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(out):
        return check.main(arguments or ["family-stage", CODE], client), out.getvalue()


class CheckTests(unittest.TestCase):
    def test_nothing_beside_it_is_the_only_all_clear(self):
        self.assertEqual(run(aws()), (0, "The approval function is the reviewed one, and nothing was put in beside it.\n"))

    def test_each_thing_that_could_be_put_in_is_found(self):
        second = [{"Functions": [{"FunctionName": FUNCTION, "Role": ROLE}, {"FunctionName": "planted", "Role": ROLE}]}]
        for changed, words in (
                ({"list_functions": second}, "planted"), ({"get_policy": [{"Policy": "{}"}]}, "allowed to call it"),
                ({"list_versions_by_function": [{"Versions": [{"Version": "$LATEST"}, {"Version": "1"}]}]}, "versions: $LATEST, 1"),
                ({"list_aliases": [{"Aliases": [{}]}]}, "an alias"), ({"list_function_url_configs": [{"FunctionUrlConfigs": [{}]}]}, "a web address"),
                ({"list_event_source_mappings": [{"EventSourceMappings": [{}]}]}, "in front of it"),
                ({"get_function_event_invoke_config": [{}]}, "sent somewhere"), ({"get_function_configuration": [held(Layers=[{}])]}, "a layer"),
                ({"get_function_configuration": [held(CodeSha256="B" * 43 + "=")]}, "code is not the reviewed one"),
                ({"get_function_configuration": [held(Handler="other.handler")]}, "reviewed ones: Handler"),
                ({"get_function_configuration": [held(LoggingConfig={"LogFormat": "Text", "LogGroup": "/example"})]}, "reviewed ones: LoggingConfig"),
                ({"get_function_configuration": [held(LoggingConfig={"LogFormat": "JSON", "ApplicationLogLevel": "FATAL", "LogGroup": f"/aws/lambda/{FUNCTION}"})]},
                 "reviewed ones: LoggingConfig"),
                ({"get_function_configuration": [held(LoggingConfig={"LogFormat": "Text", "SystemLogLevel": "WARN", "LogGroup": f"/aws/lambda/{FUNCTION}"})]},
                 "reviewed ones: LoggingConfig"),
                ({"get_function_configuration": [held(CapacityProviderConfig={"x": "y"})]}, "reviewed ones: CapacityProviderConfig"),
                ({"get_function_configuration": [held(VpcConfig={"VpcId": "vpc-example"})]}, "reviewed ones: VpcConfig"),
                ({"get_function_configuration": [held(DeadLetterConfig={"TargetArn": "x"}, SomethingNew="x")]}, "reviewed ones: DeadLetterConfig"),
                ({"get_function_configuration": [held(Environment={"Variables": {"TABLE": "x"}})]}, "reviewed ones: Environment")):
            code, said = run(aws(**changed))
            self.assertEqual(code, 1, words)
            self.assertIn(words, said)

    def test_an_idle_function_is_clear_and_one_that_changes_is_not_checked(self):
        self.assertEqual(run(aws(get_function_configuration=[held(State="Inactive", StateReason="x", StateReasonCode="Idle")]))[0], 0)
        for changed in ({"State": "Pending"}, {"State": "Failed"}, {"LastUpdateStatus": "InProgress"}, {"LastUpdateStatus": None}):
            code, said = run(aws(get_function_configuration=[held(**changed)]))
            self.assertEqual(code, 1)
            self.assertIn("NOT CHECKED", said)

    def test_what_aws_adds_one_day_is_named_and_lifts_no_rule(self):
        code, said = run(aws(get_function_configuration=[held(SomethingNew="x")]))
        self.assertEqual(code, 1)
        self.assertIn("doesn't know: SomethingNew", said)
        code, said = run(aws(get_function_configuration=[held(LoggingConfig={"LogFormat": "Text", "LogGroup": f"/aws/lambda/{FUNCTION}", "New": "x"})]))
        self.assertIn("doesn't know: LoggingConfig.New", said)
        self.assertNotIn("Take the rules off", said)

    def test_what_it_could_not_look_at_is_no_all_clear(self):
        for name in ("list_functions", "get_policy", "list_versions_by_function", "list_aliases", "list_function_url_configs", "list_event_source_mappings",
                     "get_function_event_invoke_config", "get_function_configuration"):
            code, said = run(aws(**{name: Failed("AccessDeniedException")}))
            self.assertEqual(code, 1, name)
            self.assertIn("NOT CHECKED", said)
        self.assertEqual(run(aws(list_functions=[{"Functions": []}]))[0], 1)
        for arguments in (("family-other", CODE), ("family-stage",), ("family-stage", ""), ("family-stage", "null")):
            self.assertEqual(run(aws(), *arguments)[0], 2)

    def test_the_settings_are_the_modules(self):
        main = (ROOT / "modules/family-recovery-key/main.tf").read_text()
        for line in ('handler          = "approver.handler"', 'runtime          = "python3.13"', "TABLE = aws_dynamodb_table.approvals.name, RESTORE_ROLE = local.role_arns.restore"):
            self.assertIn(line, main)


if __name__ == "__main__":
    unittest.main(verbosity=2)
