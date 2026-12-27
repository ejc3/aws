"""scripts/family-recovery-key-check.py against a made-up Lambda. Offline: python3 -S -B modules/family-recovery-key/tests/test_check.py"""
import contextlib
from datetime import datetime, timezone
import hashlib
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
NOW = datetime(2027, 1, 5, tzinfo=timezone.utc)
A_TASKS = {"Effect": "Allow", "Principal": {"Service": "ecs-tasks.amazonaws.com"}, "Action": "sts:AssumeRole", "Condition": {"StringEquals": {"aws:SourceAccount": "111122223333"}}}
# the restores' own roles, as modules/family-restore-tasks says them
RESTORES = {f"family-stage-{role}": {"name": name, "seconds": seconds, "policy": json.dumps({"may": role}), "trust": json.dumps({"Statement": [A_TASKS]} if role == "restore-keys" else {"by": role})}
            for role, name, seconds in (("restore-keys", "restore", 3600), ("restore-database", "restore", 3600), ("restore-execution", "pull", 3600), ("restore-person", "start-and-attach", 14400))}
GIVEN = json.dumps({"arn": KEY, "code_to": "message", "trial_waits": "86400", "loosened": [], "shows_code": "yes", "restores": {"rules": {"family-stage-restores": '{"Statement": [3]}'}, "roles": RESTORES}, "code": {kind: CODE for kind in check.FUNCTIONS}, "public_key_pem": "x", "runner": "family-stage-restore-keys", "mail_sha256": hashlib.sha256(b"example@example.invalid").hexdigest(), "roles": {f"family-stage-{role}": {"trust": json.dumps({"by": role}), "policy": json.dumps({"may": role})} for role in check.ROLES}})
HERE = "us-west-1:111122223333"
TOLD = {
    "ENVIRONMENT": "stage", "CODE_TO": "message", "TRIAL_WAITS": "86400", "SHOWS_CODE": "yes", "ACCOUNT": "111122223333", "APPROVALS": "family-stage-recovery-approvals", "USES": "family-stage-recovery-uses", "RULES": "/family/family-stage-recovery/rules",
    "RESTORE_ROLE": f"{ROLES}family-stage-key-copies-restore", "LOG_GROUP": "/aws/lambda/family-stage-recovery-handout", "KEPT_DAYS": "365", "CLUSTER": f"arn:aws:ecs:{HERE}:cluster/family-stage-restores",
    "PRACTICE_ROLE": f"{ROLES}family-stage-recovery-practice",
    "READY": "/family/family-stage-recovery/ready", "SECRET": "family-stage-recovery/telegram", "TOPIC": f"arn:aws:sns:{HERE}:family-stage-restore-uses", "PROGRAMS": "{}", "PLACE": "{}", "KEY": "example", "EXPECTED": "off"}
TOPIC = f"arn:aws:sns:{HERE}:family-stage-restore-uses"
FROM_THE_TOPIC = {"Effect": "Allow", "Principal": {"Service": "sns.amazonaws.com"}, "Action": "lambda:InvokeFunction",
                  "Condition": {"StringEquals": {"AWS:SourceAccount": "111122223333"}, "ArnLike": {"AWS:SourceArn": TOPIC}}}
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
        "RuntimeVersionConfig": {"RuntimeVersionArn": "x"}, "SnapStart": {"ApplyOn": "None", "OptimizationStatus": "Off"}, "State": "Active", "Timeout": 60,
        "TracingConfig": {"Mode": "PassThrough"}, "Version": "$LATEST", "VpcConfig": {"SubnetIds": [], "SecurityGroupIds": [], "VpcId": ""}, **changed}


def aws(of=FUNCTION, **changed):
    """AWS's answers. `changed`: what one of the functions gives instead, and for list_functions the whole answer."""
    names = [f"family-stage-recovery-{kind}" for kind in check.FUNCTIONS]
    listed = {None: {"Functions": [{"FunctionName": "other", "Role": f"{ROLES}other"}], "NextMarker": "2"}, "2": {"Functions": [{"FunctionName": n, "Role": f"{ROLES}{n}"} for n in names]}}
    plain = {"list_versions_by_function": {"Versions": [{"Version": "$LATEST"}]}, "list_aliases": {"Aliases": []}, "list_function_url_configs": {"FunctionUrlConfigs": []},
             "list_event_source_mappings": {"EventSourceMappings": []}, "get_function_concurrency": {}}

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
            elif name == "get_policy" and FunctionName.endswith("-phone"):
                got = {"Policy": json.dumps({"Statement": [FROM_THE_TOPIC]})}
            else:
                got = plain.get(name, Failed("ResourceNotFoundException"))
            if isinstance(got, Exception):
                raise got
            return got
        return call

    calls = ["list_functions", "get_policy", "get_function_event_invoke_config", "get_function_configuration", *plain]
    return mock.Mock(spec=calls, **{f"{name}.side_effect": answers(name) for name in calls})


RUNNER = {"Role": {"AssumeRolePolicyDocument": {"Statement": [A_TASKS]}, "MaxSessionDuration": 3600}}


MAIL, PHONE = ({"SubscriptionArn": f"{TOPIC}:{n}", "Protocol": protocol, "Endpoint": endpoint} for n, protocol, endpoint in (
    (1, "email", "example@example.invalid"), (2, "lambda", f"arn:aws:lambda:{HERE}:function:family-stage-recovery-phone")))
RULES = [f"arn:aws:events:{HERE}:rule/family-stage-restore-{tells}" for tells in ("attached", "registered", "started", "taken")]
LETS_IN = {"Effect": "Allow", "Principal": {"Service": "events.amazonaws.com"}, "Action": "sns:Publish", "Resource": TOPIC, "Condition": {"ArnEquals": {"aws:SourceArn": RULES}}}


KEEPS_OUT = {"Effect": "Deny", "Principal": {"AWS": "*"}, "Action": "sns:Publish", "Resource": TOPIC, "Condition": {
    "BoolIfExists": {"aws:PrincipalIsAWSService": "false"}, "ArnNotEquals": {"aws:PrincipalArn": [f"{ROLES}family-stage-recovery-{name}" for name in ("approver", "handout")]}}}


def is_rule(Name, **more):
    tells = Name.removeprefix("family-stage-restore-")
    return {"Name": Name, "State": "ENABLED_WITH_ALL_CLOUDTRAIL_MANAGEMENT_EVENTS", "EventPattern": json.dumps(check.patterns("family-stage", "111122223333")[tells]), **more}


# ECS and Batch: the restores' own cluster with nothing in it, another cluster with a service and a task of its own.
CLUSTERS = [f"arn:aws:ecs:{HERE}:cluster/{one}" for one in ("family-stage-restores", "family")]
RESTORE, APP = (f"arn:aws:ecs:{HERE}:task-definition/{one}:3" for one in ("family-stage-restore-keys", "family"))


def definition(taskDefinition, role=None):
    return {"taskDefinition": {"taskDefinitionArn": taskDefinition, "registeredAt": NOW, "taskRoleArn": role or f"{ROLES}{taskDefinition.split('/')[1].split(':')[0]}"}}


def standing(**changed):
    """AWS's answers about what runs. A list comes in two pages."""
    def listed(key, **by):
        return lambda nextToken=None, **asked: {key: by[asked["cluster"].rsplit("/", 1)[1].replace("-", "_")]} if nextToken else {key: [], "nextToken": "2"}
    calls = {
        "list_clusters": lambda nextToken=None: {"clusterArns": CLUSTERS[1:]} if nextToken else {"clusterArns": CLUSTERS[:1], "nextToken": "2"},
        "list_services": listed("serviceArns", family_stage_restores=[], family=[f"arn:aws:ecs:{HERE}:service/family/{n}" for n in range(12)]),
        "describe_services": lambda cluster, services: {"services": [{"serviceName": one.rsplit("/", 1)[1], "taskDefinition": APP, "deployments": [{"taskDefinition": APP}]} for one in services]} if len(services) <= 10 else None,
        "list_tasks": listed("taskArns", family_stage_restores=[], family=["task/family/2"]),
        "describe_tasks": lambda cluster, tasks: {"tasks": [{"taskArn": one, "taskDefinitionArn": RESTORE if "restores" in one else APP} for one in tasks]},
        "describe_task_definition": definition, "list_daemon_task_definitions": lambda status, nextToken=None: (_ for _ in ()).throw(ValueError("ALL needs LAST_REGISTERED")) if status == "ALL" else {"daemonTaskDefinitions": []},
        "describe_daemon_task_definition": {"daemonTaskDefinition": {}}, "describe_job_definitions": lambda status, nextToken=None: {"jobDefinitions": []}, **changed}
    return calls


def topic_policy(*statements, **more):
    return {"Attributes": {"Policy": json.dumps({"Statement": list(statements)}), **more}}


def beside(**changed):
    """AWS's answers about the roles, the key and the restores' topic."""
    calls = {"list_role_policies": lambda RoleName: {"PolicyNames": [RESTORES.get(RoleName, {"name": "all-it-may"})["name"]]}, "list_attached_role_policies": {"AttachedPolicies": []}, "list_grants": {"Grants": []},
             "list_subscriptions_by_topic": lambda TopicArn, NextToken=None: {"Subscriptions": [PHONE]} if NextToken else {"Subscriptions": [MAIL], "NextToken": "2"},
             "get_subscription_attributes": {"Attributes": {"PendingConfirmation": "false", "ConfirmationWasAuthenticated": "true"}},
             "get_data_protection_policy": {"DataProtectionPolicy": ""}, "describe_rule": is_rule, **standing(),
             "get_topic_attributes": topic_policy(LETS_IN, KEEPS_OUT), "list_targets_by_rule": {"Targets": [{"Id": "x", "Arn": TOPIC}]},
             "get_role": lambda RoleName: RUNNER if RoleName == "family-stage-restore-keys" else {"Role": {"AssumeRolePolicyDocument": {"by": RoleName.removeprefix("family-stage-")}, "MaxSessionDuration": RESTORES.get(RoleName, {"seconds": 3600})["seconds"]}},
             "get_role_policy": lambda RoleName, PolicyName: {"PolicyDocument": {"may": RoleName.removeprefix("family-stage-")}}, **changed}
    return mock.Mock(spec=list(calls), **{f"{name}.{'side_effect' if isinstance(got, Exception) or callable(got) else 'return_value'}": got for name, got in calls.items()})


def run(client, *arguments, other=None):
    other = other or beside()
    with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(out):
        return check.main(arguments or ["family-stage", GIVEN], {"lambda": client, "iam": other, "kms": other, "sns": other, "events": other, "ecs": other, "batch": other}), out.getvalue()


class CheckTests(unittest.TestCase):
    def test_nothing_beside_it_is_the_only_all_clear(self):
        self.assertEqual(run(aws(), other=beside(list_tasks=lambda cluster, nextToken=None: {"taskArns": []})), (0, "The four functions are the reviewed ones, and nothing was put in beside them.\n"))

    def test_each_thing_that_could_be_put_in_is_found(self):
        names = [f"family-stage-recovery-{kind}" for kind in check.FUNCTIONS]
        second = {"Functions": [{"FunctionName": "planted", "Role": f"{ROLES}{FUNCTION}"}, *({"FunctionName": n, "Role": f"{ROLES}{n}"} for n in names)]}
        for changed, words in (
                ({"list_functions": second}, "planted"), ({"get_policy": {"Policy": "{}"}}, "allowed to call it"),
                ({"list_versions_by_function": {"Versions": [{"Version": "$LATEST"}, {"Version": "1"}]}}, "versions: $LATEST, 1"),
                ({"list_aliases": {"Aliases": [{}]}}, "an alias"), ({"list_function_url_configs": {"FunctionUrlConfigs": [{}]}}, "a web address"),
                ({"list_event_source_mappings": {"EventSourceMappings": [{}]}}, "in front of it"),
                ({"get_function_event_invoke_config": {}}, "sent somewhere"), ({"get_function_concurrency": {"ReservedConcurrentExecutions": 0}}, "limits how often it runs"), ({"get_function_configuration": held(Layers=[{}])}, "a layer"),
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

    def test_a_function_that_could_not_finish_is_found(self):
        for one, value in (("Timeout", 1), ("MemorySize", 128), ("Architectures", ["x86_64"])):
            code, said = run(aws(get_function_configuration=held(**{one: value})))
            self.assertEqual(code, 1)
            self.assertIn(f"its settings are not the reviewed ones: {one}", said)

    def test_what_aws_adds_one_day_is_named_and_lifts_no_rule(self):
        for value in ("x", "", False, {}, None):  # one that is off may be a protection that is off
            code, said = run(aws(get_function_configuration=held(SomethingNew=value)))
            self.assertEqual(code, 1)
            self.assertIn("doesn't know: SomethingNew", said)
            code, said = run(aws(get_function_configuration=held(LoggingConfig={"LogFormat": "Text", "LogGroup": f"/aws/lambda/{FUNCTION}", "New": value})))
            self.assertIn("doesn't know: LoggingConfig.New", said)
        self.assertNotIn("FOUND", said)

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
                               ({"list_role_policies": {"PolicyNames": ["all-it-may"], "IsTruncated": True}}, "has another policy"), ({"list_grants": {"Grants": [], "Truncated": True}}, "lent to somebody"),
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

    def test_the_restores_own_roles_are_compared_too(self):
        plain = beside()
        for role, one in RESTORES.items():
            other = lambda call, answer: {call: lambda RoleName, **more: answer if RoleName == role else getattr(plain, call)(RoleName=RoleName, **more)}
            held = plain.get_role(RoleName=role)["Role"]
            for changed, words in ((other("list_role_policies", {"PolicyNames": [one["name"], "more"]}), "has another policy"), (other("list_role_policies", {"PolicyNames": ["all-it-may"]}), "has another policy"),
                                   (other("list_attached_role_policies", {"AttachedPolicies": [{"PolicyName": "x"}]}), "has another policy"), (other("get_role_policy", {"PolicyDocument": {"may": "x"}}), "may do something else"),
                                   (other("get_role", {"Role": {**held, "AssumeRolePolicyDocument": {"Statement": [A_TASKS, {**A_TASKS, "Principal": "*"}]}}}), "may be taken by others than reviewed"),
                                   (other("get_role", {"Role": {**held, "MaxSessionDuration": 43200}}), "its sessions may be longer"), (other("get_role", {"Role": {**held, "PermissionsBoundary": {"x": "x"}}}), "or it has a boundary")):
                with self.subTest(role=role, words=words):
                    code, said = run(aws(), other=beside(**changed))
                    self.assertEqual(code, 1)
                    self.assertIn(f"{role}: {words}" if "boundary" not in words else words, said)
        # without them it doesn't look at all
        given = json.loads(GIVEN)
        for wrong in (None, {}, {"roles": {}}, {"roles": {k: v for k, v in RESTORES.items() if "person" not in k}}, {"roles": {**RESTORES, "x": {}}}, {"roles": {k: {"name": v["name"]} for k, v in RESTORES.items()}}):
            self.assertIsNone(check.reviewed(json.dumps({**given, "restores": wrong}), "family-stage"))
        self.assertIsNotNone(check.reviewed(GIVEN, "family-stage"))

    def test_whoever_else_gets_the_codes_or_writes_there_is_found(self):
        stranger = {"SubscriptionArn": f"{TOPIC}:3", "Protocol": "https", "Endpoint": "https://example.invalid"}
        said = lambda *all_: {"list_subscriptions_by_topic": {"Subscriptions": list(all_)}}
        other = lambda **more: topic_policy({**LETS_IN, **more}, KEEPS_OUT)
        out = lambda **more: topic_policy(LETS_IN, {**KEEPS_OUT, **more})
        kept = lambda **more: {"get_subscription_attributes": {"Attributes": {"PendingConfirmation": "false", "ConfirmationWasAuthenticated": "true", **more}}}
        for changed, words in (
                (said(MAIL, PHONE, stranger), "3 subscriptions"), (said(MAIL), "1 subscriptions"), (said(PHONE), "1 subscriptions"), (said(MAIL, MAIL), "2 subscriptions"), (said({**MAIL, "Endpoint": "other@example.invalid"}, PHONE), "to another address"),
                (said(MAIL, {**PHONE, "Endpoint": PHONE["Endpoint"] + "2"}), "2 subscriptions"), (said({**MAIL, "SubscriptionArn": "PendingConfirmation"}, PHONE), "the email subscription isn't confirmed"),
                ({"get_subscription_attributes": {"Attributes": {"PendingConfirmation": "false", "ConfirmationWasAuthenticated": "false"}}}, "isn't confirmed so that only a signed request ends it"),
                (kept(FilterPolicy='{"kind": ["x"]}'), "the email subscription may drop messages or put them somewhere else (FilterPolicy)"), (kept(FilterPolicy='{"kind": ["x"]}'), "the lambda subscription may drop"),
                (kept(RedrivePolicy='{"deadLetterTargetArn": "x"}'), "somewhere else (RedrivePolicy)"), (kept(ReplayPolicy='{"x": "y"}'), "somewhere else (ReplayPolicy)"),
                (kept(DeliveryPolicy='{"x": "y"}'), "somewhere else (DeliveryPolicy)"), (kept(RawMessageDelivery="true"), "somewhere else (RawMessageDelivery)"), (kept(NotKnownYet="x"), "somewhere else (NotKnownYet)"),
                *(({"get_topic_attributes": topic_policy(LETS_IN, KEEPS_OUT, **{one: "x"})}, f"keeps or copies messages ({one})") for one in ("ArchivePolicy", "DeliveryPolicy", "LambdaFailureFeedbackRoleArn", "MaximumMessageSize", "NotKnownYet")),
                # "{}" and "false" are messages of their own for a target, and nothing else is empty by its look either
                *(({"list_targets_by_rule": {"Targets": [{"Id": "x", "Arn": TOPIC, one: value}]}}, f"what AWS recorded ({one})") for one in ("Input", "InputPath", "InputTransformer", "NotKnownYet")
                  for value in ("{}", "false", "", "[]", "null", "0", {}, [], False, None)),
                *(({"describe_rule": lambda Name, more={one: value}: is_rule(Name, **more)}, f"has more settings ({one})") for one, value in (
                    ("ScheduleExpression", "{}"), ("RoleArn", "false"), ("NotKnownYet", "{}"), ("NotKnownYet", "false"), ("NotKnownYet", ""), ("EventBusName", "other"))),
                *((kept(**{one: value}), f"somewhere else ({one})") for one, value in (
                    ("RedrivePolicy", "{}"), ("RedrivePolicy", "false"), ("ReplayPolicy", "{}"), ("DeliveryPolicy", "{}"), ("FilterPolicy", "false"), ("FilterPolicyScope", "MessageBody"), ("RawMessageDelivery", "{}"), ("NotKnownYet", "false"),
                    ("NotKnownYet", "{}"), ("NotKnownYet", ""))),
                *(({"get_topic_attributes": topic_policy(LETS_IN, KEEPS_OUT, **{one: value})}, f"keeps or copies messages ({one})") for one, value in (
                    ("ArchivePolicy", "{}"), ("DeliveryPolicy", "{}"), ("DisplayName", "false"), ("KmsMasterKeyId", "false"), ("TracingConfig", "Active"), ("FifoTopic", "true"), ("NotKnownYet", "false"),
                    ("NotKnownYet", "{}"), ("NotKnownYet", ""))),
                ({"get_data_protection_policy": {"DataProtectionPolicy": "{}"}}, "keeps or copies messages (DataProtectionPolicy)"),
                *(({"list_targets_by_rule": {"Targets": [{"Id": "x", "Arn": TOPIC, one: value}]}}, "doesn't just pass on") for one, value in (
                    ("Input", "x"), ("InputPath", "$.x"), ("RoleArn", "x"), ("DeadLetterConfig", {"Arn": "x"}), ("RetryPolicy", {"MaximumRetryAttempts": 0}), ("NotKnownYet", "x"))),
                ({"get_data_protection_policy": {"DataProtectionPolicy": '{"Name": "x"}'}}, "stops, keeps or copies messages (DataProtectionPolicy)"), ({"get_topic_attributes": topic_policy(LETS_IN, KEEPS_OUT, KmsMasterKeyId="x")}, "sealed with a key"),
                ({"get_topic_attributes": topic_policy(LETS_IN)}, "doesn't keep out everybody"), ({"get_topic_attributes": topic_policy(KEEPS_OUT)}, "others than its four event rules"),
                ({"get_topic_attributes": out(Condition=LETS_IN["Condition"])}, "doesn't keep out everybody"), ({"get_topic_attributes": out(Principal={"AWS": "444455556666"})}, "doesn't keep out everybody"),
                ({"get_topic_attributes": out(Condition={**KEEPS_OUT["Condition"], "StringEquals": {"aws:PrincipalAccount": "x"}})}, "doesn't keep out everybody"), ({"get_topic_attributes": out(Effect="Allow")}, "others than"),
                ({"get_topic_attributes": out(Condition={**KEEPS_OUT["Condition"], "ArnNotEquals": {"aws:PrincipalArn": [f"{ROLES}other", *KEEPS_OUT["Condition"]["ArnNotEquals"]["aws:PrincipalArn"]]}})}, "doesn't keep out everybody"),
                ({"get_topic_attributes": topic_policy(LETS_IN, KEEPS_OUT, {**LETS_IN, "Principal": "*"})}, "others than its four event rules"), ({"get_topic_attributes": other(Principal={"AWS": "444455556666"})}, "others than"),
                ({"get_topic_attributes": other(Condition={"ArnLike": {"aws:SourceArn": f"arn:aws:events:{HERE}:rule/family-stage-restore-*"}})}, "others than"), ({"get_topic_attributes": other(Condition={})}, "others than"),
                ({"get_topic_attributes": other(Condition={"ArnEquals": {"aws:SourceArn": [*RULES, RULES[0] + "x"]}})}, "others than"), ({"get_topic_attributes": other(Action="sns:*")}, "others than"),
                ({"list_targets_by_rule": {"Targets": [{"Id": "x", "Arn": TOPIC, "InputTransformer": {"InputTemplate": "x"}}]}}, "family-stage-restore-taken: it doesn't just pass on"),
                ({"list_targets_by_rule": {"Targets": []}}, "doesn't just pass on"),
                ({"list_targets_by_rule": lambda Rule, NextToken=None: {"Targets": [{"Id": "y", "Arn": "x"}]} if NextToken else {"Targets": [{"Id": "x", "Arn": TOPIC}], "NextToken": "2"}}, "doesn't just pass on"),
                *(({"describe_rule": lambda Name, more=more: is_rule(Name, **more)}, "family-stage-restore-attached: it is off, or tells of something else") for more in (
                    {"State": "DISABLED"}, {"State": "ENABLED"}, {"EventPattern": None}, {"ScheduleExpression": "rate(1 day)"}, {"RoleArn": "x"}, {"ManagedBy": "x"}, {"NotKnownYet": "x"},
                    *({"EventPattern": json.dumps({k: v for k, v in check.patterns("family-stage", "111122223333")["attached"].items() if k != left})} for left in ("source", "account", "detail")),
                    {"EventPattern": json.dumps({**check.patterns("family-stage", "111122223333")["attached"], "source": ["aws.ecs", "example"]})}))):
            with self.subTest(changed=words):
                code, text = run(aws(), other=beside(**changed))
                self.assertEqual(code, 1, words)
                self.assertIn(words, text)
                self.assertNotIn("@", text)
        # the same policy as AWS may give it back: one value with or without its list, in any order
        again = topic_policy({**KEEPS_OUT, "Sid": "x", "Principal": "*", "Action": ["SNS:Publish"]}, {**LETS_IN, "Condition": {"ArnEquals": {"aws:SourceArn": RULES[::-1]}}})
        self.assertEqual(run(aws(), other=beside(get_topic_attributes=again))[0], 0)
        self.assertEqual(run(aws(), other=beside(**kept(FilterPolicy="{}")))[0], 0)
        # everything that AWS says where nothing was added
        whole = {"Owner": "111122223333", "TopicArn": TOPIC, "EffectiveDeliveryPolicy": '{"http": {}}'}
        self.assertEqual(run(aws(), other=beside(
            get_topic_attributes=topic_policy(LETS_IN, KEEPS_OUT, **whole, DisplayName="", SubscriptionsConfirmed="2", SubscriptionsPending="0", SubscriptionsDeleted="0", TracingConfig="PassThrough", SignatureVersion="1", KmsMasterKeyId="", DeliveryPolicy="", FifoTopic="false", ContentBasedDeduplication="false", ApplicationSuccessFeedbackSampleRate="0", FirehoseSuccessFeedbackSampleRate="0", HTTPSuccessFeedbackSampleRate="0", LambdaSuccessFeedbackSampleRate="0", SQSSuccessFeedbackSampleRate="0"),
            describe_rule=lambda Name: is_rule(Name, Arn="x", CreatedBy="111122223333", EventBusName="default", ResponseMetadata={"x": 1}),
            **kept(**whole, Protocol="email", Endpoint="x", SubscriptionArn="x", SubscriptionPrincipal="x", RawMessageDelivery="false", FilterPolicy="{}", FilterPolicyScope="MessageAttributes")))[0], 0)
        for name in ("list_subscriptions_by_topic", "get_subscription_attributes", "get_topic_attributes", "get_data_protection_policy", "list_targets_by_rule"):
            self.assertIn("NOT CHECKED", run(aws(), other=beside(**{name: Failed("AccessDeniedException")}))[1])

    def test_whatever_somebody_started_with_a_restores_role_is_found(self):
        other = f"arn:aws:ecs:{HERE}:task-definition/example:1"  # a name that says nothing, and a restore's role
        roles = lambda taskDefinition: definition(taskDefinition, f"{ROLES}family-stage-restore-database" if taskDefinition == other else None)
        service = lambda **more: lambda cluster, services: {"services": [{"serviceName": "x", "taskDefinition": APP, **more}]}
        for changed, words in (
                ({"describe_services": service(taskDefinition=other)}, "a service runs with a restore's role: family/x"), ({"describe_services": service(deployments=[{"taskDefinition": other}])}, "a service runs"),
                ({"describe_services": service(taskSets=[{"taskDefinition": other}])}, "a service runs"), ({"describe_tasks": lambda cluster, tasks: {"tasks": [{"taskArn": "task/family/2", "taskDefinitionArn": other}]}}, "outside the restores' cluster"),
                ({"list_daemon_task_definitions": lambda status, nextToken=None: {"daemonTaskDefinitions": [{"arn": "x/example:1"}]},
                  "describe_daemon_task_definition": {"daemonTaskDefinition": {"taskRoleArn": f"{ROLES}family-stage-restore-keys"}}}, "a daemon may run with a restore's role: example:1"),
                ({"describe_job_definitions": lambda status, nextToken=None: {"jobDefinitions": [{"jobDefinitionArn": "x/example:1", "ecsProperties": {"taskProperties": [{"taskRoleArn": f"{ROLES}family-stage-restore-keys"}]}}]}}, "a batch job may run")):
            code, said = run(aws(), other=beside(describe_task_definition=roles, **changed))
            self.assertEqual(code, 1, words)
            self.assertIn(words, said)
        given = {"overrides": {"containerOverrides": [{"name": "x"}], "taskRoleArn": f"{ROLES}family-stage-restore-database"}}  # a role that is given at the start
        code, said = run(aws(), other=beside(describe_tasks=lambda cluster, tasks: {"tasks": [{"taskArn": one, "taskDefinitionArn": APP, **given} for one in tasks]}))
        self.assertEqual(code, 1)
        self.assertIn("a task outside the restores' cluster runs with a restore's role: family/2", said)
        # In the restores' own cluster nothing may run, however good it looks: untouched and by its name a restore, with something given at its start (known
        # today or not), by another revision or name, on a machine, or still starting. It's named by what AWS says of it, never by what its starter wrote.
        one = "task/family-stage-restores/1"
        there = standing(list_tasks=lambda cluster, nextToken=None: {"taskArns": [one] if cluster.endswith("/family-stage-restores") else []})["list_tasks"]
        good = {"taskArn": one, "taskDefinitionArn": RESTORE, "launchType": "FARGATE", "lastStatus": "RUNNING", "startedAt": NOW, "startedBy": "example\nFOUND: x",
                "containers": [{"name": "restore", "imageDigest": "x"}], "overrides": {"containerOverrides": [{"name": "restore"}], "inferenceAcceleratorOverrides": []}}
        for more in ({}, *({"overrides": {field: value}} for field, value in (("taskRoleArn", "x"), ("executionRoleArn", "x"), ("cpu", "4096"), ("memory", "8192"), ("ephemeralStorage", {"sizeInGiB": 100}), ("notKnownYet", "x"))),
                     *({"overrides": {"containerOverrides": [{"name": "restore", field: ["x"]}]}} for field in ("command", "environment", "environmentFiles", "notKnownYet")),
                     {"taskDefinitionArn": RESTORE[:-1] + "9"}, {"taskDefinitionArn": RESTORE.replace("-keys", "-database")}, {"taskDefinitionArn": APP}, {"launchType": "EC2"},
                     {"lastStatus": "PENDING", "startedAt": None, "createdAt": NOW, "containers": []}):
            with self.subTest(task=more):
                code, said = run(aws(), other=beside(list_tasks=there, describe_tasks=lambda cluster, tasks: {"tasks": [{**good, **more}]}))
                self.assertEqual(code, 1)
                revision = more.get("taskDefinitionArn", RESTORE).rsplit("/", 1)[1]
                self.assertIn(f"FOUND: a task runs in the restores' cluster: family-stage-restores/1, {revision}, since 2027-01-05 00:00:00+00:00. Stop it", said)
                self.assertNotIn("FOUND: x", said)
        for name in standing():
            if name != "describe_daemon_task_definition":
                self.assertIn("NOT CHECKED", run(aws(), other=beside(**{name: Failed("AccessDeniedException")}))[1], name)
        some = lambda cluster, services: {"services": [], "failures": [{"arn": "x", "reason": "x"}]}
        self.assertIn("NOT CHECKED: AWS didn't describe all services", run(aws(), other=beside(describe_services=some))[1])
        old = beside()
        del old.list_daemon_task_definitions  # an SDK from before there were any
        self.assertIn("NOT CHECKED: the boto3 of this machine is too old", run(aws(), other=old)[1])

    def test_the_rehearsals_task_is_looked_at_while_there_is_one_and_expected_only_then(self):
        name = "family-stage-restore-rehearsal"
        given, one = json.loads(GIVEN), {"name": "restore", "seconds": 3600, "policy": json.dumps({"may": "x"}), "trust": json.dumps({"Statement": [A_TASKS]})}
        both = {**given, "rehearsal_runner": name, "restores": {**given["restores"], "roles": {**RESTORES, name: one}}}
        self.assertIsNotNone(check.reviewed(json.dumps({**given, "rehearsal_runner": None}), "family-stage"))
        self.assertIsNotNone(check.reviewed(json.dumps(both), "family-stage"))
        for wrong in ({**both, "restores": given["restores"]}, {**both, "rehearsal_runner": None}, {**both, "rehearsal_runner": "family-stage-restore-keys"}):
            self.assertIsNone(check.reviewed(json.dumps(wrong), "family-stage"))

    def test_a_runner_s_role_that_somebody_else_may_take_is_found(self):
        plain = beside().get_role
        for trust in ([], [A_TASKS, {**A_TASKS, "Principal": {"AWS": "arn:aws:iam::111122223333:root"}}], [{**A_TASKS, "Principal": "*"}], [{**A_TASKS, "Action": "sts:*"}],
                      [{k: v for k, v in A_TASKS.items() if k != "Condition"}], [{**A_TASKS, "Condition": {"StringEquals": {"aws:SourceAccount": "444455556666"}}}]):
            role = lambda RoleName: {"Role": {"AssumeRolePolicyDocument": {"Statement": trust}, "MaxSessionDuration": 3600}} if RoleName == "family-stage-restore-keys" else plain(RoleName)
            code, said = run(aws(), other=beside(get_role=role))
            self.assertEqual(code, 1)
            self.assertIn("family-stage-restore-keys: may be taken by others than the container service", said)

    def test_the_hourly_look_is_called_by_its_schedule_alone(self):
        for policy in ([SCHEDULE, SCHEDULE], [], [{**SCHEDULE, "Principal": "*"}], [{**SCHEDULE, "Condition": {}}], [{**SCHEDULE, "Action": "lambda:*"}]):
            code, said = run(aws(of="family-stage-recovery-check", get_policy={"Policy": json.dumps({"Statement": policy})}))
            self.assertIn("check: somebody besides its schedule", said)
        for policy in ([FROM_THE_TOPIC, FROM_THE_TOPIC], [SCHEDULE], [{**FROM_THE_TOPIC, "Condition": {}}], [{**FROM_THE_TOPIC, "Action": "lambda:*"}]):
            code, said = run(aws(of="family-stage-recovery-phone", get_policy={"Policy": json.dumps({"Statement": policy})}))
            self.assertIn("phone: somebody besides its schedule or its topic", said)

    def test_a_code_that_goes_to_whoever_approves_is_found(self):
        """As somebody would set it to approve and open without the owner."""
        other = held("family-stage-recovery-approver", Environment={"Variables": {**{one: TOLD[one] for one in check.SETTINGS["approver"]}, "CODE_TO": "person"}})
        plain = aws()
        code, said = run(aws(of="family-stage-recovery-approver", get_function_configuration=other))
        self.assertEqual(code, 1, said)
        self.assertIn("approver:", said)
        self.assertIsNone(check.reviewed(json.dumps({**json.loads(GIVEN), "code_to": "x"}), "family-stage"))
        # staging may be reviewed so, for practices without the owner, and production never
        machine = json.dumps({**json.loads(GIVEN), "code_to": "machine"})
        self.assertIsNotNone(check.reviewed(machine, "family-stage"))
        self.assertIsNone(check.reviewed(machine.replace("family-stage", "family-prod"), "family-prod"))
        self.assertIsNotNone(check.reviewed(GIVEN.replace("family-stage", "family-prod"), "family-prod"))

    def test_a_trial_that_waits_shorter_than_reviewed_is_found(self):
        for kind in ("approver", "handout"):
            other = held(f"family-stage-recovery-{kind}", Environment={"Variables": {**{one: TOLD[one] for one in check.SETTINGS[kind]}, "TRIAL_WAITS": "0"}})
            code, said = run(aws(of=f"family-stage-recovery-{kind}", get_function_configuration=other))
            self.assertEqual(code, 1, said)
            self.assertIn(f"{kind}:", said)
        self.assertIsNone(check.reviewed(json.dumps({**json.loads(GIVEN), "trial_waits": "60"}), "family-stage"))

    def test_the_settings_are_the_modules(self):
        main = (ROOT / "modules/family-recovery-key/main.tf").read_text()
        given = {name: set(re.findall(r"^ +([A-Z_]+)\s+= ", part, re.M)) for name, part in (
            ("shared", re.search(r"\n  settings = \{(.*?)\n  \}", main, re.S)[1]), ("handout", re.search(r"settings = merge\(local\.settings, \{\n(.*?)\n      \}\)", main, re.S)[1]),
            ("phone", re.search(r'"phone\.py".*?settings\s+= (\{.*?\})', main, re.S)[1].replace("{", "\n ").replace(", ", "\n ")),
            ("check", re.search(r'"check\.py".*?settings = \{(.*?)\n      \}', main, re.S)[1]))}
        self.assertIn("settings = merge(local.settings, { CODE_TO = local.code_to", main)
        self.assertEqual({"approver": given["shared"] | {"CODE_TO"}, "handout": given["shared"] | given["handout"], "check": given["check"], "phone": given["phone"]}, check.SETTINGS)
        self.assertIn('name     = "all-it-may"', main)
        self.assertEqual(len(re.findall(r"^    \w+\s+= local\.\w+_policy$", main, re.M)), len(check.ROLES))
        for line in ('handler          = "${each.key}.handler"', 'runtime          = "python3.13"', "log_days = 365", 'architectures    = ["arm64"]', "memory_size      = 256", "timeout          = 60 "):
            self.assertIn(line, main)


    def test_role_trust_tolerates_single_element_list_normalization_and_nonzero_feedback_is_found(self):
        given = json.loads(GIVEN)
        trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"AWS": ["arn:aws:iam::111122223333:role/jumpbox-admin-role"]}, "Action": "sts:AssumeRole", "Condition": {"StringEquals": {"aws:RequestedRegion": "us-west-1"}}}]}
        aws_trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"AWS": "arn:aws:iam::111122223333:role/jumpbox-admin-role"}, "Action": "sts:AssumeRole", "Condition": {"StringEquals": {"aws:RequestedRegion": "us-west-1"}}}]}
        given["restores"]["roles"]["family-stage-restore-person"]["trust"] = json.dumps(trust)
        base_get_role = beside().get_role
        norm_role = lambda RoleName: {"Role": {"AssumeRolePolicyDocument": aws_trust, "MaxSessionDuration": RESTORES[RoleName]["seconds"]}} if RoleName == "family-stage-restore-person" else base_get_role(RoleName)
        self.assertEqual(run(aws(), "family-stage", json.dumps(given), other=beside(get_role=norm_role))[0], 0)
        code, text = run(aws(), other=beside(get_topic_attributes=topic_policy(LETS_IN, KEEPS_OUT, LambdaSuccessFeedbackSampleRate="100")))
        self.assertEqual(code, 1)
        self.assertIn("LambdaSuccessFeedbackSampleRate", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
