#!/usr/bin/env python3
"""After Family's recovery key is made, and each time its two rules go back on: is anything there that was put in while they were off?

The rules keep the four functions and their roles as they are, and Terraform doesn't see what is added beside them: a second function
with the same role, other code in a function itself, a permission for another account to call it, a version, an alias, a web address, a place where its answers go, or a
queue in front of it. Nor another policy, trust or longer session on one of the roles, those of the restores among them, or a grant on the key. Nor who gets the messages with the codes, nor what somebody started with a restore's role that would go on. This looks for each and changes nothing. README, "Family recovery key", says when to run it.

  python3 scripts/family-recovery-key-check.py family-stage "$(terraform output -json family_recovery_key | jq -c .stage)"

on an administration machine, with credentials for the role this repository applies with in the copies' account. The second argument has the
key's ARN, the digests of the reviewed code by function, and each role as reviewed.
Ends with 0 only if it could look at everything and found nothing.
"""
import hashlib
import json
import re
import sys

REGION = "us-west-1"
FUNCTIONS = ("approver", "check", "handout", "phone")
# What AWS records of a restore's task goes to the topic by these rules, and by no other (modules/family-restore-tasks).
TELLS = ("attached", "registered", "started", "taken")
ROLES = ("key-copies-restore", "recovery-approver", "recovery-check", "recovery-handout", "recovery-key-end", "recovery-operator", "recovery-phone", "recovery-practice")
# The restores' own (modules/family-restore-tasks): the two programs', the one that fetches their images, and the person's.
RESTORES = ("restore-database", "restore-execution", "restore-keys", "restore-person")
# What each function is told (modules/family-recovery-key/main.tf). The values that name something in here are compared.
SETTINGS = {
    "approver": {"APPROVALS", "CLUSTER", "CODE_TO", "ENVIRONMENT", "PROGRAMS", "TOPIC", "TRIAL_WAITS"},
    "check": {"ACCOUNT", "APPROVALS", "ENVIRONMENT", "EXPECTED", "KEPT_DAYS", "KEY", "LOG_GROUP", "READY", "RULES", "USES"},
    "handout": {"APPROVALS", "CLUSTER", "ENVIRONMENT", "KEPT_DAYS", "KEY", "LOG_GROUP", "PLACE", "PRACTICE_ROLE", "PROGRAMS", "RESTORE_ROLE", "RULES", "TOPIC", "TRIAL_WAITS", "USES"},
    "phone": {"ENVIRONMENT", "SECRET", "SHOWS_CODE", "TOPIC"},
}


# What AWS says of every function and what decides nothing here.
PLAIN = {"Architectures", "CodeSha256", "CodeSize", "ConfigSha256", "Description", "Environment", "EphemeralStorage", "FunctionArn", "FunctionName",
         "Handler", "LastModified", "LastUpdateStatus", "LastUpdateStatusReason", "LastUpdateStatusReasonCode", "Layers", "LoggingConfig", "MemorySize",
         "PackageType", "ResponseMetadata", "RevisionId", "Role", "Runtime", "RuntimeVersionConfig", "SnapStart", "State", "StateReason",
         "StateReasonCode", "Timeout", "TracingConfig", "Version", "VpcConfig"}
# What the reviewed function doesn't have.
NOT_OURS = {"AcceleratorConfig", "CapacityProviderConfig", "DeadLetterConfig", "DurableConfig", "FileSystemConfigs", "ImageConfigResponse", "KMSKeyArn",
            "MasterArn", "RuntimeConfig", "SigningJobArn", "SigningProfileVersionArn", "TenancyConfig"}

# What AWS may say of the restores' topic, a subscription to it, a rule that tells it something and that rule's target, each with its own values: nothing is
# empty by its look, since "{}" is no filter for a subscription and a message of its own for a target. ANY: it decides nothing, or is compared below.
# Every other value, and every other field with whatever value, isn't the reviewed one's.
ANY = None
OF_THE_TOPIC = {
    "ApplicationSuccessFeedbackSampleRate": ("0",), "ContentBasedDeduplication": ("false",), "DeliveryPolicy": ("",), "DisplayName": ("",), "EffectiveDeliveryPolicy": ANY, "FifoTopic": ("false",),
    "FirehoseSuccessFeedbackSampleRate": ("0",), "HTTPSuccessFeedbackSampleRate": ("0",), "KmsMasterKeyId": ("",), "LambdaSuccessFeedbackSampleRate": ("0",), "Owner": ANY,
    "Policy": ANY, "SQSSuccessFeedbackSampleRate": ("0",), "SignatureVersion": ("1", "2"), "SubscriptionsConfirmed": ANY, "SubscriptionsDeleted": ANY, "SubscriptionsPending": ANY, "TopicArn": ANY, "TracingConfig": ("PassThrough",)}
OF_A_SUBSCRIPTION = {
    "ConfirmationWasAuthenticated": ANY, "EffectiveDeliveryPolicy": ANY, "Endpoint": ANY, "FilterPolicy": ("", "{}"), "FilterPolicyScope": ("MessageAttributes",), "Owner": ANY, "PendingConfirmation": ANY,
    "Protocol": ANY, "RawMessageDelivery": ("false",), "SubscriptionArn": ANY, "SubscriptionPrincipal": ANY, "TopicArn": ANY}
OF_A_RULE = {"Arn": ANY, "CreatedBy": ANY, "Description": ANY, "EventBusName": ("default",), "EventPattern": ANY, "Name": ANY, "ResponseMetadata": ANY, "State": ANY}
OF_A_TARGET = {"Arn": ANY, "Id": ANY}


def unlike(held, reviewed_):
    return sorted(key for key, value in held.items() if key not in reviewed_ or reviewed_[key] is not ANY and value not in reviewed_[key])


def pages(call, key, **asked):
    marker = {}
    while True:
        page = call(**asked, **marker)
        yield from page.get(key) or []
        if not page.get("NextMarker"):
            return
        marker = {"Marker": page["NextMarker"]}


def absent(call, **asked):
    """Whether AWS says that there is none. Any other error is no answer, and is raised."""
    try:
        call(**asked)
    except Exception as error:
        if getattr(error, "response", {}).get("Error", {}).get("Code") == "ResourceNotFoundException":
            return True
        raise
    return False


def same(variables, name, kind, account, key):
    """Whether a function is told what the reviewed one is. Who may ask, for what and from where is compared by the plan, which reads it too."""
    expected = {"CODE_TO": key["code_to"], "SHOWS_CODE": key["shows_code"], "TRIAL_WAITS": key["trial_waits"], "ENVIRONMENT": {"family-stage": "stage", "family-prod": "production"}[name], "ACCOUNT": account,
                "APPROVALS": f"{name}-recovery-approvals", "USES": f"{name}-recovery-uses", "RULES": f"/family/{name}-recovery/rules", "READY": f"/family/{name}-recovery/ready", "SECRET": f"{name}-recovery/telegram",
                "RESTORE_ROLE": f"arn:aws:iam::{account}:role/{name}-key-copies-restore", "PRACTICE_ROLE": f"arn:aws:iam::{account}:role/{name}-recovery-practice", "LOG_GROUP": f"/aws/lambda/{name}-recovery-handout", "KEPT_DAYS": "365",
                "CLUSTER": f"arn:aws:ecs:{REGION}:{account}:cluster/{name}-restores", "TOPIC": f"arn:aws:sns:{REGION}:{account}:{name}-restore-uses"}
    return set(variables) == SETTINGS[kind] and all(variables[key] == value for key, value in expected.items() if key in variables)


def check_one(aws, name, kind, terraform):
    function, found = f"{name}-recovery-{kind}", []
    holders = [one["FunctionName"] for one in pages(aws.list_functions, "Functions", FunctionVersion="ALL") if one["Role"].endswith(f":role/{function}")]
    if function not in holders:
        raise RuntimeError(f"{function} isn't there with its own role")
    if len(holders) > 1:
        found.append(f"its role is on {len(holders)} functions or versions, and may be on one: {', '.join(sorted(holders))}")
    held = aws.get_function_configuration(FunctionName=function)
    account = held["Role"].split(":")[4]
    if kind in ("check", "phone"):  # its schedule or its topic, and nobody else
        policy = json.loads(aws.get_policy(FunctionName=function)["Policy"])["Statement"]
        service, condition = {
            "check": ("events", {"ArnLike": {"AWS:SourceArn": f"arn:aws:events:{REGION}:{account}:rule/{function}"}}),
            "phone": ("sns", {"StringEquals": {"AWS:SourceAccount": account}, "ArnLike": {"AWS:SourceArn": f"arn:aws:sns:{REGION}:{account}:{name}-restore-uses"}})}[kind]
        if len(policy) != 1 or policy[0].get("Principal") != {"Service": f"{service}.amazonaws.com"} or policy[0].get("Effect") != "Allow" or \
                policy[0].get("Action") != "lambda:InvokeFunction" or policy[0].get("Condition") != condition:
            found.append("somebody besides its schedule or its topic is allowed to call it")
    elif not absent(aws.get_policy, FunctionName=function):
        found.append("somebody outside the account, or a service, is allowed to call it")
    versions = [one["Version"] for one in pages(aws.list_versions_by_function, "Versions", FunctionName=function)]
    if versions != ["$LATEST"]:
        found.append(f"it has published versions: {', '.join(versions)}")
    for call, key, what in ((aws.list_aliases, "Aliases", "an alias"), (aws.list_function_url_configs, "FunctionUrlConfigs", "a web address"),
                            (aws.list_event_source_mappings, "EventSourceMappings", "a queue or stream in front of it")):
        if list(pages(call, key, FunctionName=function)):
            found.append(f"it has {what}")
    if aws.get_function_concurrency(FunctionName=function).get("ReservedConcurrentExecutions") is not None:
        found.append("a number of its own limits how often it runs: with none left, its calls wait and are dropped")
    if not absent(aws.get_function_event_invoke_config, FunctionName=function):
        found.append("its answers may be sent somewhere")
    # Inactive is a function that nobody has called for weeks, and this one is called only for a restore.
    if held.get("State") not in ("Active", "Inactive") or held.get("LastUpdateStatus") != "Successful":
        raise RuntimeError(f"{function} is {held.get('State')}, its last change {held.get('LastUpdateStatus')}. If AWS is still at it, run this again in a "
                           "minute. If one says Failed, find out why first")
    if held["CodeSha256"] != terraform["code"][kind]:
        found.append("its code is not the reviewed one")
    # with a second to run in, or little memory, it would end before a code is sent
    settings = {"Handler": f"{kind}.handler", "Runtime": "python3.13", "PackageType": "Zip", "Architectures": ["arm64"], "MemorySize": 256, "Timeout": 60}
    odd = [key for key, value in settings.items() if held.get(key) != value]
    variables = (held.get("Environment") or {}).get("Variables") or {}
    if not same(variables, name, kind, account, terraform):
        odd.append("Environment")
    # The whole of it: a level could keep what the function writes out of its log.
    logging = held.get("LoggingConfig") or {}
    if logging.get("LogFormat") != "Text" or logging.get("LogGroup") != f"/aws/lambda/{function}" or \
            logging.get("ApplicationLogLevel") or logging.get("SystemLogLevel"):
        odd.append("LoggingConfig")
    if (held.get("VpcConfig") or {}).get("VpcId"):
        odd.append("VpcConfig")
    odd += sorted(key for key in NOT_OURS if held.get(key))
    if odd:
        found.append(f"its settings are not the reviewed ones: {', '.join(odd)}")
    if held.get("Layers"):
        found.append("other code runs beside it (a layer)")
    unknown = sorted(key for key in held if key not in PLAIN | NOT_OURS)
    unknown += sorted(f"LoggingConfig.{key}" for key in logging
                      if key not in ("ApplicationLogLevel", "LogFormat", "LogGroup", "SystemLogLevel"))
    if unknown and not found:  # nobody put these in: AWS says more than it did when this was written
        raise RuntimeError(f"AWS says something of {function} that this check doesn't know: {', '.join(unknown)}. Read what it means, and add it here in review")
    return found


def plain(statement):
    """A policy's statement in one form: AWS gives a single value back with or without a list, and "*" as {"AWS": "*"}."""
    listed = lambda value: sorted(str(one) for one in (value if isinstance(value, list) else [value]))
    principal = statement.get("Principal")
    return {"Effect": statement.get("Effect"), "Principal": {kind: listed(who) for kind, who in ({"AWS": "*"} if principal == "*" else principal or {}).items()},
            "Action": [action.lower() for action in listed(statement.get("Action"))], "Resource": listed(statement.get("Resource")),
            "Condition": {operator: {key: listed(value) for key, value in keys.items()} for operator, keys in (statement.get("Condition") or {}).items()},
            **{key: value for key, value in statement.items() if key.startswith("Not")}}


def same_policy(held, reviewed_):
    """Whether two IAM policy documents match semantically, tolerating AWS's single-element list normalization."""
    if isinstance(held, dict) and isinstance(reviewed_, dict) and "Statement" in held and "Statement" in reviewed_:
        stmts = lambda doc: doc["Statement"] if isinstance(doc["Statement"], list) else [doc["Statement"]]
        extra = lambda doc: {k: v for k, v in doc.items() if k not in ("Version", "Statement")}
        return (held.get("Version") == reviewed_.get("Version") and extra(held) == extra(reviewed_) and
                sorted((plain(s) for s in stmts(held)), key=str) == sorted((plain(s) for s in stmts(reviewed_)), key=str))
    return held == reviewed_


def tokens(call, key, token="nextToken", **asked):
    more = {}
    while True:
        page = call(**asked, **more)
        yield from page.get(key) or []
        if not page.get(token):
            return
        more = {token: page[token]}


def standing(aws, name):
    """What runs or could be started with a role of the restores and isn't a restore a person started: a service goes on by itself, a daemon
    too, and whoever may start a batch job needs no right to its role. The rule on who starts a restore refuses only new ones. And in the restores' own cluster
    nothing may run at all: that it's a reviewed restore, started as reviewed, can't be told from here for sure, and one that is good can be started again."""
    ours, ecs, known, found = f"role/{name}-restore-", aws["ecs"], {}, []

    def takes(definition):
        if definition not in known:
            known[definition] = ours in json.dumps(ecs.describe_task_definition(taskDefinition=definition)["taskDefinition"], default=str)
        return known[definition]

    def described(call, key, listed, size, **asked):
        for i in range(0, len(listed), size):
            page = call(**asked, **{key: listed[i:i + size]})
            if [one for one in page.get("failures") or [] if one.get("reason") != "MISSING"]:
                raise RuntimeError(f"AWS didn't describe all {key}")
            yield from page[key]

    for cluster in tokens(ecs.list_clusters, "clusterArns"):
        short = cluster.rsplit("/", 1)[1]
        for service in described(ecs.describe_services, "services", list(tokens(ecs.list_services, "serviceArns", cluster=cluster)), 10, cluster=cluster):
            used = {service.get("taskDefinition"), *(one.get("taskDefinition") for kind in ("deployments", "taskSets") for one in service.get(kind) or [])}
            if any(takes(definition) for definition in sorted(used - {None})):
                found.append(f"a service runs with a restore's role: {short}/{service['serviceName']}")
        for task in described(ecs.describe_tasks, "tasks", list(tokens(ecs.list_tasks, "taskArns", cluster=cluster)), 100, cluster=cluster):
            which = f"{short}/{task['taskArn'].rsplit('/', 1)[1]}"
            if short == f"{name}-restores":  # and not startedBy: that is whatever its starter wrote
                found.append(f"a task runs in the restores' cluster: {which}, {task['taskDefinitionArn'].rsplit('/', 1)[1]}, since {task.get('startedAt') or task.get('createdAt')}. "
                             "Stop it, for which the rules stay on, and start a restore again only afterwards")
            elif takes(task["taskDefinitionArn"]) or ours in json.dumps(task.get("overrides") or {}, default=str):  # a role can be given at the start, too
                found.append(f"a task outside the restores' cluster runs with a restore's role: {which}")
    if not hasattr(ecs, "list_daemon_task_definitions"):
        raise RuntimeError("the boto3 of this machine is too old to see ECS's daemons")
    for status in ("ACTIVE", "DELETE_IN_PROGRESS"):
        for one in tokens(ecs.list_daemon_task_definitions, "daemonTaskDefinitions", status=status):
            if ours in json.dumps(ecs.describe_daemon_task_definition(daemonTaskDefinition=one["arn"])["daemonTaskDefinition"], default=str):
                found.append(f"a daemon may run with a restore's role: {one['arn'].rsplit('/', 1)[1]}")
    for one in tokens(aws["batch"].describe_job_definitions, "jobDefinitions", status="ACTIVE"):
        if ours in json.dumps(one, default=str):
            found.append(f"a batch job may run with a restore's role: {one['jobDefinitionArn'].rsplit('/', 1)[1]}")
    return found


def patterns(name, account):
    """What the four event rules tell of, as modules/family-restore-tasks has it."""
    families = [f"{name}-restore-database", f"{name}-restore-keys"]
    details = {
        "attached": {"eventName": ["ExecuteCommand"], "requestParameters": {"cluster": [{"wildcard": f"*{name}-restores"}]}},
        "registered": {"eventName": ["RegisterTaskDefinition"], "requestParameters": {"family": families}},
        "started": {"eventName": ["RunTask", "StartTask"], "requestParameters": {"taskDefinition": [{"wildcard": f"*{family}*"} for family in families]}},
        "taken": {"eventName": ["AssumeRole"], "requestParameters": {"roleArn": [f"arn:aws:iam::{account}:role/{name}-restore-person"]}}}
    return {tells: {"source": ["aws.sts" if tells == "taken" else "aws.ecs"], "account": [account], "detail-type": ["AWS API Call via CloudTrail"], "detail": detail} for tells, detail in details.items()}


def ordered(value):
    """The same pattern in one order: EventBridge doesn't care for it."""
    if isinstance(value, dict):
        return {key: ordered(one) for key, one in sorted(value.items())}
    return sorted((ordered(one) for one in value), key=str) if isinstance(value, list) else value


def readers(aws, name, account, mail):
    """Who gets the messages with the codes, and who may write there. Whoever subscribed before the rules went on would go on getting them."""
    topic, found = f"arn:aws:sns:{REGION}:{account}:{name}-restore-uses", []
    subscribed = list(tokens(aws["sns"].list_subscriptions_by_topic, "Subscriptions", "NextToken", TopicArn=topic))
    if sorted(one["Protocol"] for one in subscribed) != ["email", "lambda"] or \
            [one["Endpoint"] for one in subscribed if one["Protocol"] == "lambda"] != [f"arn:aws:lambda:{REGION}:{account}:function:{name}-recovery-phone"]:
        found.append(f"the restores' topic: {len(subscribed)} subscriptions, and it has to be the owner's mail and the function for the phone")
    if any(hashlib.sha256(one["Endpoint"].lower().encode()).hexdigest() != mail for one in subscribed if one["Protocol"] == "email"):
        found.append("the restores' topic: the mail goes to another address than the reviewed one")
    for one in subscribed:
        held = aws["sns"].get_subscription_attributes(SubscriptionArn=one["SubscriptionArn"])["Attributes"] if one["SubscriptionArn"].startswith(topic) else {}
        if held.get("PendingConfirmation") != "false" or held.get("ConfirmationWasAuthenticated") != "true":
            found.append(f"the restores' topic: the {one['Protocol']} subscription isn't confirmed so that only a signed request ends it")
        # The functions say nothing beside the message, so a filter would drop every code and nobody would hear. A queue for what didn't
        # arrive would keep the codes.
        kept = unlike(held, OF_A_SUBSCRIPTION)
        if kept:
            found.append(f"the restores' topic: the {one['Protocol']} subscription may drop messages or put them somewhere else ({', '.join(kept)})")
    rules = [f"arn:aws:events:{REGION}:{account}:rule/{name}-restore-{tells}" for tells in TELLS]
    held = aws["sns"].get_topic_attributes(TopicArn=topic)["Attributes"]
    more = unlike(held, OF_THE_TOPIC) + ["DataProtectionPolicy"] * bool(aws["sns"].get_data_protection_policy(ResourceArn=topic).get("DataProtectionPolicy"))
    if more:
        found.append(f"the restores' topic: it is sealed with a key, or something changes, stops, keeps or copies messages ({', '.join(more)})")
    said = [plain(statement) for statement in json.loads(held["Policy"])["Statement"]]
    publishers = sorted(f"arn:aws:iam::{account}:role/{name}-recovery-{function}" for function in ("approver", "handout"))
    expected = [  # modules/family-restore-tasks, topic_policy
        {"Effect": "Allow", "Principal": {"Service": ["events.amazonaws.com"]}, "Action": ["sns:publish"], "Resource": [topic], "Condition": {"ArnEquals": {"aws:SourceArn": rules}}},
        {"Effect": "Deny", "Principal": {"AWS": ["*"]}, "Action": ["sns:publish"], "Resource": [topic],
         "Condition": {"ArnNotEquals": {"aws:PrincipalArn": publishers}, "BoolIfExists": {"aws:PrincipalIsAWSService": ["false"]}}}]
    if sorted(said, key=str) != sorted(expected, key=str):
        found.append("the restores' topic: its policy lets others than its four event rules in, or doesn't keep out everybody but the two functions")
    for tells, pattern in patterns(name, account).items():
        is_ = aws["events"].describe_rule(Name=f"{name}-restore-{tells}")
        more = unlike(is_, OF_A_RULE)
        if ordered(json.loads(is_.get("EventPattern") or "{}")) != ordered(pattern) or more or is_.get("State") != "ENABLED_WITH_ALL_CLOUDTRAIL_MANAGEMENT_EVENTS":
            found.append(f"{name}-restore-{tells}: it is off, or tells of something else than the reviewed one" + (f", or has more settings ({', '.join(more)})" if more else ""))
    for rule in rules:
        targets = list(tokens(aws["events"].list_targets_by_rule, "Targets", "NextToken", Rule=rule.rsplit("/", 1)[1]))
        more = sorted({key for one in targets for key in unlike(one, OF_A_TARGET)})
        if [one["Arn"] for one in targets] != [topic] or more:
            found.append(f"{rule.rsplit('/', 1)[1]}: it doesn't just pass on to the topic what AWS recorded" + (f" ({', '.join(more)})" if more else ""))
    return found


def check(aws, name, key):
    """key: what Terraform's output says of it."""
    found = [f"{kind}: {one}" for kind in FUNCTIONS for one in check_one(aws["lambda"], name, kind, key)]
    roles = {**{role: {"name": "all-it-may", "seconds": 3600, **one} for role, one in key["roles"].items()}, **key["restores"]["roles"]}
    for role, reviewed_ in sorted(roles.items()):
        own, attached = aws["iam"].list_role_policies(RoleName=role), aws["iam"].list_attached_role_policies(RoleName=role)
        if own["PolicyNames"] != [reviewed_["name"]] or attached["AttachedPolicies"] or own.get("IsTruncated") or attached.get("IsTruncated"):
            found.append(f"{role}: has another policy than its own")
            continue
        held = aws["iam"].get_role(RoleName=role)["Role"]
        if not same_policy(held["AssumeRolePolicyDocument"], json.loads(reviewed_["trust"])):
            found.append(f"{role}: may be taken by others than reviewed")
        if not same_policy(aws["iam"].get_role_policy(RoleName=role, PolicyName=reviewed_["name"])["PolicyDocument"], json.loads(reviewed_["policy"])):
            found.append(f"{role}: may do something else than reviewed")
        # A longer one is a sign that somebody took a session while the rules were off, which could still be going.
        if held["MaxSessionDuration"] != reviewed_["seconds"] or held.get("PermissionsBoundary"):
            found.append(f"{role}: its sessions may be longer or shorter than reviewed, or it has a boundary")
    # The hand-out knows a task by its role's session, which is named after it. Whoever else could take that role could name one like a task.
    account = key["arn"].split(":")[4]
    for runner in [one for one in (key["runner"], key.get("rehearsal_runner")) if one]:
        trust = aws["iam"].get_role(RoleName=runner)["Role"]["AssumeRolePolicyDocument"]["Statement"]
        if not trust or any(s.get("Effect") != "Allow" or s.get("Principal") != {"Service": "ecs-tasks.amazonaws.com"} or s.get("Action") != "sts:AssumeRole" or
                            (s.get("Condition") or {}).get("StringEquals", {}).get("aws:SourceAccount") != account for s in trust):
            found.append(f"{runner}: may be taken by others than the container service")
    found += readers(aws, name, account, key["mail_sha256"]) + standing(aws, name)
    # a grant lets somebody use the key past its policy
    lent = aws["kms"].list_grants(KeyId=key["arn"])
    if lent["Grants"] or lent.get("Truncated"):
        found.append("the key: is lent to somebody by a grant")
    return found


def reviewed(text, name):
    """What Terraform says of the key, or None if that isn't what it is."""
    try:
        given = json.loads(text)
        key, codes = given["arn"], given["code"]
        good = re.fullmatch(r"[0-9a-f]{64}", given["mail_sha256"]) and re.fullmatch(rf"{name}-restore[a-z-]*", given["runner"]) and sorted(given["roles"]) == sorted(f"{name}-{role}" for role in ROLES) and sorted(given["restores"]["roles"]) == sorted(f"{name}-{role}" for role in (*RESTORES, *(["restore-rehearsal"] if given.get("rehearsal_runner") else []))) and \
            given["code_to"] in ("message", "person", *(["machine"] if name == "family-stage" else [])) and given["trial_waits"] in ("0", "86400") and isinstance(given["loosened"], list) and given["shows_code"] in ("yes", "no") and given.get("rehearsal_runner") in (None, f"{name}-restore-rehearsal") and \
            all(sorted(one) == ["name", "policy", "seconds", "trust"] for one in given["restores"]["roles"].values()) and sorted(codes) == sorted(FUNCTIONS) and all(re.fullmatch(r"[A-Za-z0-9+/]{43}=", codes[f]) for f in FUNCTIONS) and re.fullmatch(rf"arn:aws:kms:{REGION}:\d{{12}}:key/[0-9a-z-]+", key)
    except (ValueError, KeyError, TypeError):
        return None
    return given if good else None


def main(arguments, client=None):
    given = reviewed(arguments[1], arguments[0]) if len(arguments) == 2 and re.fullmatch(r"family-(stage|prod)", arguments[0]) else None
    if given is None:
        print("usage: family-recovery-key-check.py family-stage|family-prod '<terraform's output for it, as JSON>'", file=sys.stderr)
        return 2
    if client is None:
        import boto3
        client = {name: boto3.client(name, region_name=REGION) for name in ("lambda", "iam", "kms", "sns", "events", "ecs", "batch")}
    try:
        found = check(client, arguments[0], given)
    except Exception as error:
        print(f"NOT CHECKED: {error}. Don't rely on the rules until this has run.", file=sys.stderr)
        return 1
    for line in found:
        print(f"FOUND: {line}")
    print("Remove it and check again. What the rules hold comes off only while they are off." if found else "The four functions are the reviewed ones, and nothing was put in beside them.")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
