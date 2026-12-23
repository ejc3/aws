#!/usr/bin/env python3
"""Who may launch and terminate what, once the renders and Starts host classes exist beside the fleet's other classes, on
staging (fcvm-fleet.tf) and on production (fcvm-fleet-prod.tf, fcvm-fleet-prod-renders.tf): the same requests, decided on
each stack's own policies.

Renders each coordinator's launch policies (its inline policy, prod's launch policy, the renders policy and the stack
scope) with Terraform's console in an empty module (no providers, credentials or network; every id is made up), then
decides requests with a small evaluator of exactly the operators those policies use. Offline evidence about the policy
text, not a live refusal. Needs a terraform binary, and fails without one.

Run from the repo root:  python3 -S -B scripts/test-fcvm-fleet-starts.py
"""
from fnmatch import fnmatchcase
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
TF = (ROOT / "fcvm-fleet.tf").read_text()
RELEASE = (ROOT / "fcvm-fleet-ami-release.tf").read_text()
PROD = (ROOT / "fcvm-fleet-prod.tf").read_text()
PROD_CLASSES = (ROOT / "fcvm-fleet-prod-renders.tf").read_text()
HAIKU = (ROOT / "bedrock-haiku.tf").read_text()
ACCOUNT = "111122223333"
REGIONS = ["us-east-2", "us-west-2", "us-east-1"]
EAST = "us-east-1"
STARTS_TYPE = re.search(r'\n  fcvm_fleet_starts_type\s+= "([^"]+)"\n', TF)
STARTS_TYPE = STARTS_TYPE[1] if STARTS_TYPE else "none"
TYPES = {"tile": "g4dn.xlarge", "host": "g4dn.metal", "renders": "m8gd.metal-24xl", "starts": "c9gd.metal-48xl"}


def arn(kind, name, region=EAST, account=ACCOUNT):
    return f"arn:aws:ec2:{region}:{account}:{kind}/{name}"


TEMPLATE = {kind: arn("launch-template", f"lt-{i:017x}") for i, kind in enumerate(TYPES, 1)}
GROUP = {"tile": f"sg-{1:017x}", "host": f"sg-{1:017x}", "renders": f"sg-{2:017x}", "starts": f"sg-{3:017x}"}
SUBNETS = [f"subnet-{i:017x}" for i in range(6)]


def region_module(region, renders, starts):
    """What modules/fcvm-fleet-region gives the root for a region, with made-up ids."""
    here = region == EAST
    def own(kind, on, subnets):
        on = on and here
        return {f"{kind}_template_names": [f"fcvm-fleet-{kind}"] if on else [], f"{kind}_template_arns": [TEMPLATE[kind]] if on else [],
                f"{kind}_subnet_ids": subnets if on else [], f"{kind}_types": [TYPES[kind]] if on else []}
    return {"subnet_ids": SUBNETS if here else [f"subnet-{i:017x}" for i in range({"us-east-2": 3, "us-west-2": 4}[region])], "security_group_id": GROUP["host"],
            "tile_template_arns": [TEMPLATE["tile"]] * 3 if here else [], **own("host", True, SUBNETS[:5]),
            **own("renders", renders, SUBNETS[:5]), **own("starts", starts, SUBNETS[:4]),
            "renders_security_group_ids": [GROUP["renders"]] if renders and here else [],
            "starts_security_group_ids": [GROUP["starts"]] if starts and here else []}


def policy(header, source=TF, stack="stage"):
    """The jsonencode(...) expression of the policy resource, its references to other resources made up."""
    body = source[source.index(header):]
    text = body[:body.index("\n}\n")].split("policy = jsonencode(", 1)[1]
    depth = 1
    for end, c in enumerate(text):
        depth += {"(": 1, ")": -1}.get(c, 0)
        if depth == 0:
            break
    text = text[:end]
    text = text.replace("${aws_s3_bucket.fcvm_fleet_coordinator_state.arn}", "arn:aws:s3:::fcvm-fleet-coordinator-state-" + ACCOUNT)
    text = text.replace("aws_s3_bucket.fcvm_fleet_coordinator_state.arn", f'"arn:aws:s3:::fcvm-fleet-coordinator-state-{ACCOUNT}"')
    # Prod's indexed roles and secrets, and no broadcast channel.
    text = re.sub(r"\[for channel in aws_ivs_channel\.\w+ : \{.*?\n    \}\]", "[]", text, flags=re.S)
    text = re.sub(r"aws_iam_role\.fcvm_fleet_(\w+)\[0\]\.arn", lambda m: f'"arn:aws:iam::{ACCOUNT}:role/fcvm-fleet-{m[1]}"', text)
    text = re.sub(r"aws_secretsmanager_secret\.(\w+)\[0\]\.arn", lambda m: f'"arn:aws:secretsmanager:us-east-2:{ACCOUNT}:secret:{m[1]}-abcdef"', text)
    text = re.sub(r"aws_secretsmanager_secret\.(\w+)\[\*\]\.arn", lambda m: f'["arn:aws:secretsmanager:us-east-2:{ACCOUNT}:secret:{m[1]}-abcdef"]', text)
    text = re.sub(r"aws_iam_role\.fcvm_fleet_(\w+)\[\*\]\.arn", lambda m: f'["arn:aws:iam::{ACCOUNT}:role/fcvm-fleet-{m[1]}"]', text)
    text = re.sub(r"aws_iam_role\.fcvm_fleet_(\w+)\.arn", lambda m: f'"arn:aws:iam::{ACCOUNT}:role/fcvm-fleet-{m[1]}"', text)
    text = re.sub(r"filesha256\([^)]*\)", '"' + "a" * 64 + '"', text)
    return text.replace("each.value.", f"local.fcvm_fleet_{stack}{'_stack' if stack == 'prod' else ''}.").replace("each.key", f'"{stack}"')


def evaluate(text, expression):
    """A Terraform expression over the given configuration, with no provider."""
    with tempfile.TemporaryDirectory(prefix="fcvm-fleet-starts-test-") as tmp:
        Path(tmp, "main.tf").write_text(text)
        out = subprocess.run(["terraform", "console", "-no-color"], input=f"jsonencode({expression})\n", capture_output=True, text=True, cwd=tmp, timeout=120)
    if out.returncode or out.stderr.strip():
        raise RuntimeError(out.stderr)
    return json.loads(json.loads(out.stdout.strip()))


def render(renders=True, starts=True):
    """The policies, by Terraform itself, for the given classes."""
    launch = TF.split("\nlocals {\n  fcvm_fleet_tile_template_arns = concat(", 1)[1].split("\n}\n", 1)[0]
    launch = "  fcvm_fleet_tile_template_arns = concat(" + launch
    launch = re.sub(r"  fcvm_fleet_regional = \{\n.*?\n  \}\n", "", launch, flags=re.S)
    launch = re.sub(r"module\.fcvm_fleet_(east|west)(\d)\.", lambda m: f'local.fcvm_fleet_regional["us-{m[1]}-{m[2]}"].', launch)
    # What names the classes to the coordinator, whose emptiness gates their policies.
    names = "".join(re.search(r"\n  fcvm_fleet_%s_templates = .*" % c, TF)[0] for c in ("renders", "starts"))
    given = {"fcvm_fleet_account_id": ACCOUNT, "fcvm_fleet_regions": REGIONS,
             "fcvm_fleet_stage": {"fleet": "stage", "state_key": "state.json", "untagged_spot_requests": True},
             "fcvm_fleet_secret_arn": {"tls": f"arn:aws:secretsmanager:us-east-2:{ACCOUNT}:secret:fcvm-fleet/stage/tls-abcdef"},
             # At their real length: the inline policy is close to its limit.
             **{name: re.search(r'\n  %s\s+= "([^"]+)"' % name, HAIKU)[1] for name in ("bedrock_haiku_profile", "bedrock_haiku_model")},
             "fcvm_fleet_regional": {r: region_module(r, renders, starts) for r in REGIONS}}
    text = "variable \"fcvm_ami_pipeline_enabled\" {\n  default = true\n}\nvariable \"fcvm_fleet_tile_amis\" {\n  default = {}\n}\n"
    text += "variable \"fcvm_fleet_host_amis\" {\n  default = {}\n}\nlocals {\n"
    text += "".join(f"  {k} = {json.dumps(v)}\n" for k, v in given.items()) + names + "\n" + launch + "\n"
    headers = {"inline": 'resource "aws_iam_role_policy" "fcvm_fleet_coordinator_task"',
               "classes": 'resource "aws_iam_policy" "fcvm_fleet_coordinator_renders"',
               "scope": 'resource "aws_iam_policy" "fcvm_fleet_stack_scope"'}
    text += "".join(f"  policy_{k} = {policy(h)}\n" for k, h in headers.items()) + "}\n"
    documents = evaluate(text, "{%s}" % ", ".join(f"{k} = local.policy_{k}" for k in headers))
    if not renders:
        del documents["classes"]  # its count: no renders template
    return documents


def published(generation=7, line="kvm-arm.mode=nested arm64.nv2", **changes):
    """The renders pointer as the publisher writes it (publish.py promote_renders), with the image's boot line."""
    return {"version": 1, "track": "renders", "generation": generation, "versions": {"us-east-1/lt-1": 2}, "previous": {"renders_amis": {}},
            "renders_amis": {"us-west-2": {"arm64": "ami-1"}, "us-east-1": {"arm64": "ami-2"}},
            "build": {"fcvm_commit": "a" * 40, "boot_params": line, "hugepages": 34000}, **changes}


CREATED = {"version": 1, "track": "renders", "generation": 0, "renders_amis": {}, "versions": {}, "build": None, "previous": None}


def prod_locals(regional, pointer=None, first=7, **classes):
    """Prod's locals about the two classes, over what its region module gives, a value of its pointer and its switches."""
    text = PROD_CLASSES.split("\nlocals {\n", 1)[1].split("\n}\n", 1)[0] + "\n"
    text = re.sub(r"\n  fcvm_fleet_prod_renders_agent_args = .*?\n  \]\) : \"\"\n", "\n", text, flags=re.S)
    text = re.sub(r"\n  fcvm_fleet_prod_renders_release = .*", "", text)
    text = re.sub(r"\n  fcvm_fleet_prod_classes = .*", "", text)
    given = {"fcvm_fleet_account_id": ACCOUNT, "fcvm_fleet_prod_region": EAST, "fcvm_fleet_prod_regional": regional,
             "fcvm_fleet_renders_first_open_generation": first, "fcvm_fleet_starts_first_generation": first,
             "fcvm_fleet_prod_renders_release": [CREATED if pointer is None else pointer],
             "fcvm_fleet_prod_classes": {"pages": True, "starts": True, **classes}}
    return "".join(f"  {k} = {json.dumps(v)}\n" for k, v in given.items()) + text


def render_prod(renders=True, starts=True, **classes):
    """render() for the production coordinator."""
    launch = PROD[PROD.index("  fcvm_fleet_prod_tile_template_arns "):PROD.index("  # The regions prod's coordinator is given")]
    given = {"fcvm_fleet_prod_stack": {"fleet": "prod", "state_key": "prod/state.json", "untagged_spot_requests": False},
             "fcvm_fleet_prod_tile_amis": {}, "fcvm_fleet_prod_host_amis": {},
             "fcvm_fleet_tile_types": ["g4dn.xlarge", "g5g.xlarge"], "fcvm_fleet_host_types": ["g4dn.metal", "g5g.metal"],
             **{name: re.search(r'\n  %s\s+= "([^"]+)"' % name, HAIKU)[1] for name in ("bedrock_haiku_profile", "bedrock_haiku_model")}}
    headers = {"inline": ('resource "aws_iam_role_policy" "fcvm_fleet_prod_coordinator_task"', PROD),
               "launch": ('resource "aws_iam_policy" "fcvm_fleet_prod_coordinator_launch"', PROD),
               "classes": ('resource "aws_iam_policy" "fcvm_fleet_prod_coordinator_renders"', PROD_CLASSES),
               "scope": ('resource "aws_iam_policy" "fcvm_fleet_stack_scope"', TF)}
    text = "variable \"fcvm_ami_pipeline_enabled\" {\n  default = true\n}\nlocals {\n" + prod_locals({EAST: region_module(EAST, renders, starts)}, **classes)
    text += "".join(f"  {k} = {json.dumps(v)}\n" for k, v in given.items()) + launch
    text += "".join(f"  policy_{k} = {policy(h, source, 'prod')}\n" for k, (h, source) in headers.items()) + "}\n"
    documents = evaluate(text, "{%s, templates = local.fcvm_fleet_prod_class_template_arns}" % ", ".join(f"{k} = local.policy_{k}" for k in headers))
    if not documents.pop("templates"):
        del documents["classes"]  # its count
    return documents


def image_has_starts(pointer, pipeline=True, first=7):
    """fcvm_active_renders_image_has_starts for a value of the renders pointer, by Terraform itself."""
    gate = re.search(r"\n  fcvm_active_renders_image_has_starts = (.*)\n", RELEASE)[1]
    gate = gate.replace("data.aws_ssm_parameter.fcvm_ami_renders_release[0].value", "sensitive(var.pointer)")
    gate = gate.replace("local.fcvm_fleet_starts_first_generation", json.dumps(first))
    with tempfile.TemporaryDirectory(prefix="fcvm-fleet-starts-test-") as tmp:
        Path(tmp, "main.tf").write_text('variable "fcvm_ami_pipeline_enabled" {\n  type = bool\n}\nvariable "pointer" {\n  type = string\n}\n'
                                        "locals {\n  gate = %s\n}\n" % gate)
        out = subprocess.run(["terraform", "console", "-no-color", "-var=fcvm_ami_pipeline_enabled=" + str(pipeline).lower(),
                              "-var=pointer=" + json.dumps(pointer)], input="local.gate\n", capture_output=True, text=True, cwd=tmp, timeout=120)
    if out.returncode or out.stderr.strip():
        raise RuntimeError(out.stderr)
    return json.loads(out.stdout)


def as_list(value):
    return value if isinstance(value, list) else [value]


def holds(operator, key, wanted, context):
    """One operator on one key. A missing key fails a positive test and passes a negated or IfExists one, as in IAM."""
    base = operator.removesuffix("IfExists")
    if base == "Null":
        return (key not in context) == (as_list(wanted)[0] == "true")
    if key not in context:
        return base != operator or base.startswith("StringNot")
    equal = any(fnmatchcase(context[key], w) if base.startswith("Arn") else context[key] == w for w in as_list(wanted))
    if base in ("StringEquals", "ArnLike", "ArnEquals", "Bool"):
        return equal
    if base == "StringNotEquals":
        return not equal
    raise AssertionError(f"this evaluator does not know {operator}")


def allowed(documents, action, resource, context):
    """IAM's answer over the documents, and the statements that gave it."""
    matched = {"Allow": [], "Deny": []}
    for document in documents.values():
        for s in document["Statement"]:
            if (any(fnmatchcase(action, a) for a in as_list(s["Action"])) and any(fnmatchcase(resource, r) for r in as_list(s["Resource"]))
                    and all(holds(op, k, v, context) for op, tests in s.get("Condition", {}).items() for k, v in tests.items())):
                matched[s["Effect"]].append(s["Sid"])
    return bool(matched["Allow"]) and not matched["Deny"], matched


class Decisions(unittest.TestCase):
    STACK, OTHER, RENDER = "stage", "prod", staticmethod(render)
    CONSOLES = ("starts",)  # a GPU host's is in a policy of its own on staging, fcvm-fleet-coordinator-host-console

    @classmethod
    def setUpClass(cls):
        cls.both, cls.renders_only, cls.neither = cls.RENDER(), cls.RENDER(starts=False), cls.RENDER(renders=False, starts=False)

    def launch(self, template, instance_type=None, purpose=None, market="spot", documents=None, fleet=None, **context):
        """(allowed, why) for the instance that a launch from `template` creates."""
        context = {"ec2:LaunchTemplate": TEMPLATE[template], "ec2:InstanceType": instance_type or TYPES[template],
                   "aws:RequestTag/Purpose": "fcvm-fleet-" + (purpose or template), "aws:RequestTag/Fleet": fleet or self.STACK,
                   "aws:RequestTag/Market": market, "ec2:InstanceMarketType": market, "aws:RequestedRegion": EAST, **context}
        return allowed(documents or self.both, "ec2:RunInstances", arn("instance", "*"), {k: v for k, v in context.items() if v is not None})

    def test_the_type_is_the_one_measured(self):
        self.assertEqual(STARTS_TYPE, TYPES["starts"])

    def test_each_template_launches_its_own_type_and_purpose_and_no_other(self):
        every_type = [*TYPES.values(), "g5g.xlarge", "g5g.metal", "c8gd.metal-48xl", "c9gd.metal-24xl"]
        own = {**{k: {v} for k, v in TYPES.items()}, "tile": {"g4dn.xlarge", "g5g.xlarge"}, "host": {"g4dn.metal", "g5g.metal"}}
        for template in TYPES:
            for instance_type in every_type:
                for purpose in [*TYPES, "gpubox"]:
                    with self.subTest(template=template, type=instance_type, purpose=purpose):
                        ok, why = self.launch(template, instance_type, purpose)
                        self.assertEqual(ok, instance_type in own[template] and purpose == template, why)

    def test_the_two_fleet_denies_hold_for_every_other_type_and_purpose(self):
        for instance_type in ("c8gd.metal-48xl", "c9gd.metal-24xl", "c9g.metal-48xl", "p5.48xlarge"):
            self.assertIn("FleetTypesOnly", self.launch("starts", instance_type)[1]["Deny"])
        for purpose in ("gpubox", "ami-builder"):
            self.assertIn("FleetInstancesAreTagged", self.launch("starts", purpose=purpose)[1]["Deny"])

    def test_a_launch_must_carry_its_own_stacks_tag(self):
        for template in TYPES:
            self.assertTrue(self.launch(template)[0], template)
            self.assertIn("LaunchOnlyThisStacksInstances", self.launch(template, fleet=self.OTHER)[1]["Deny"])

    def test_the_starts_class_is_spot_only_and_the_others_keep_their_fallback(self):
        self.assertTrue(self.launch("starts")[0])
        # EC2's own market key was not among the keys of a recorded CreateFleet denial (fixtures/
        # fcvm-fleet-create-fleet-context.json), so a launch without it must still work, and still be refused on demand.
        self.assertTrue(self.launch("starts", **{"ec2:InstanceMarketType": None})[0])
        self.assertFalse(self.launch("starts", market="on-demand")[0])
        self.assertFalse(self.launch("starts", market="on-demand", **{"ec2:InstanceMarketType": None})[0])
        self.assertFalse(self.launch("starts", **{"ec2:InstanceMarketType": "on-demand"})[0])
        self.assertFalse(self.launch("starts", **{"aws:RequestTag/Market": None})[0])
        for template in ("host", "renders", "tile"):
            self.assertTrue(self.launch(template, market="on-demand")[0], template)

    def test_a_starts_launch_uses_its_zones_group_and_image_kind(self):
        image = {"ec2:Owner": ACCOUNT, "ec2:ResourceTag/Purpose": "fcvm-fleet", "ec2:ResourceTag/FleetImageKind": "renders",
                 "ec2:ResourceTag/FleetImageValidated": "true", "ec2:ResourceTag/GuardHelperSHA256": "a" * 64, "ec2:Public": "false"}
        def ask(resource, action="ec2:RunInstances", **context):
            return allowed(self.both, action, resource, {"ec2:LaunchTemplate": TEMPLATE["starts"], **context})[0]
        for kind in ("volume", "network-interface"):
            self.assertTrue(ask(arn(kind, "*")), kind)
        for action in ("ec2:RunInstances", "ec2:CreateFleet"):
            for resource in (arn("subnet", SUBNETS[0]), arn("security-group", GROUP["starts"]), TEMPLATE["starts"]):
                self.assertTrue(ask(resource, action), resource)
            self.assertTrue(ask("arn:aws:ec2:us-east-1::image/ami-1", action, **image))
            self.assertFalse(ask("arn:aws:ec2:us-east-1::image/ami-1", action, **{**image, "ec2:ResourceTag/FleetImageKind": "host"}))
        self.assertFalse(ask(arn("subnet", SUBNETS[5])))
        self.assertFalse(ask(arn("security-group", GROUP["host"])))

    def test_each_template_launches_into_its_own_group_only(self):
        # A launch from a template can still name another group. The Starts group admits 443 from anywhere and the renders
        # group nothing (#1412), so a renders host launched into the Starts group would be open to everyone.
        for template in ("renders", "starts", "host"):
            for group in ("renders", "starts", "host"):
                with self.subTest(template=template, group=group):
                    ok, why = allowed(self.both, "ec2:RunInstances", arn("security-group", GROUP[group]), {"ec2:LaunchTemplate": TEMPLATE[template]})
                    self.assertEqual(ok, group == template, why)

    def test_it_terminates_and_reads_the_console_of_its_own_stacks_hosts_only(self):
        for action, own in (("ec2:TerminateInstances", ("tile", "host", "renders", "starts")), ("ec2:GetConsoleOutput", self.CONSOLES)):
            for purpose in (*TYPES, "gpubox"):
                for fleet in ("stage", "prod"):
                    ok, why = allowed(self.both, action, arn("instance", "i-1"), {"ec2:ResourceTag/Purpose": "fcvm-fleet-" + purpose,
                                      "ec2:ResourceTag/Fleet": fleet, "aws:RequestedRegion": EAST})
                    scoped = fleet == self.STACK or action == "ec2:GetConsoleOutput"  # the scope policy denies changes, not reads
                    self.assertEqual(ok, purpose in own and scoped, (action, purpose, fleet, why))

    def test_without_a_starts_template_nothing_of_the_class_is_granted(self):
        for documents in (self.renders_only, self.neither):
            self.assertNotRegex(json.dumps(documents), r"(?i)starts|c9gd")
            self.assertFalse(self.launch("starts", documents=documents)[0])
            self.assertTrue(self.launch("host", documents=documents)[0])
        self.assertTrue(self.launch("renders", documents=self.renders_only)[0])
        self.assertFalse(self.launch("renders", documents=self.neither)[0])

    def test_only_a_released_image_with_the_starts_role_makes_the_class(self):
        role, before, created = published(), published(line="kvm-arm.mode=nested numa=off arm64.nv2"), CREATED
        self.assertIs(image_has_starts(role), True)
        self.assertIs(image_has_starts({**role, "generation": 8}), True)
        # The class opens 443 to everyone, so only releases from the reviewed generation on make it, and none while no
        # generation is named.
        self.assertIs(image_has_starts({**role, "generation": 6}), False)
        self.assertIs(image_has_starts(role, first=None), False)
        for name, pointer, pipeline in (("an image before the role", before, True), ("no release", created, True),
                                        ("no build record", {**role, "build": None}, True), ("the pipeline off", role, False)):
            with self.subTest(name):
                self.assertIs(image_has_starts(pointer, pipeline), False)

    def test_the_policies_fit_iams_limits(self):
        # 10,240 characters for a role's inline policies together (this is the only one), 6,144 for a managed policy,
        # whitespace not counted.
        for name, document in self.both.items():
            self.assertLessEqual(len(json.dumps(document, separators=(",", ":"))), 10240 if name == "inline" else 6144, name)


class ProdDecisions(Decisions):
    """Every decision above on production's policies, then what is production's own."""
    STACK, OTHER, RENDER = "prod", "stage", staticmethod(render_prod)
    CONSOLES = ("host", "starts")

    def test_only_a_released_image_with_the_starts_role_makes_the_class(self):
        # Prod's own expressions, on prod's own pointer: what the region module is given.
        def given(pointer, **options):
            wanted = {"amis": "renders_amis", "open": "renders_ingress_open", "starts": "starts_enabled"}
            return evaluate("locals {\n" + prod_locals({}, pointer, **options) + "}\n", "{%s}" % ", ".join(f"{k} = local.fcvm_fleet_prod_{v}" for k, v in wanted.items()))
        image, off = {"arm64": "ami-2"}, {"amis": {}, "open": False, "starts": False}
        for name, pointer, options, expected in (
                ("the pointer as created", None, {}, off),
                ("at the first generation", published(), {}, {"amis": image, "open": True, "starts": True}),
                ("after it", published(8), {}, {"amis": image, "open": True, "starts": True}),
                ("before it", published(6), {}, {"amis": image, "open": False, "starts": False}),
                ("no generation named", published(), {"first": None}, {"amis": image, "open": False, "starts": False}),
                ("an image before the Starts role", published(line="kvm-arm.mode=nested numa=off arm64.nv2"), {}, {"amis": image, "open": True, "starts": False}),
                ("no build record", published(build=None), {}, {"amis": image, "open": True, "starts": False}),
                ("Starts switched off", published(), {"starts": False}, {"amis": image, "open": True, "starts": False}),
                ("Pages switched off", published(), {"pages": False}, {"amis": image, "open": True, "starts": True}),
                ("both switched off", published(), {"pages": False, "starts": False}, {"amis": {}, "open": True, "starts": False})):
            with self.subTest(name):
                self.assertEqual(given(pointer, **options), expected)

    # What this tree switches on: neither class, until a promoted image exists and a change of its own turns them on.
    SWITCHES = {"pages": False, "starts": False}

    def test_the_switches_of_this_tree_decide_whatever_the_pointer_names(self):
        said = re.search(r"\n  fcvm_fleet_prod_classes = (\{.*\})\n", PROD_CLASSES)[1]
        self.assertEqual(evaluate("", said), self.SWITCHES)
        on = any(self.SWITCHES.values())
        given = evaluate("locals {\n" + prod_locals({}, published(99), **self.SWITCHES) + "}\n",
                         "[local.fcvm_fleet_prod_renders_amis, local.fcvm_fleet_prod_starts_enabled]")
        self.assertEqual(given, [{"arm64": "ami-2"} if on else {}, self.SWITCHES["starts"]])

    def test_starts_alone_is_granted_without_the_renders_class(self):
        # local.fcvm_fleet_prod_classes.pages = false: the renders template exists, and the coordinator may not use it.
        alone = render_prod(pages=False)
        self.assertTrue(self.launch("starts", documents=alone)[0])
        self.assertFalse(self.launch("renders", documents=alone)[0])
        self.assertFalse(self.launch("starts", market="on-demand", documents=alone)[0])
        self.assertNotIn("m8gd", json.dumps(alone))

    def test_the_coordinator_is_given_a_class_only_with_its_template_and_its_switch(self):
        names = ("renders_templates", "renders_subnets", "starts_templates", "starts_subnets", "class_purposes")
        def given(renders=True, starts=True, **classes):
            text = "locals {\n" + prod_locals({EAST: region_module(EAST, renders, starts)}, **classes) + "}\n"
            return evaluate(text, "[%s]" % ", ".join(f"local.fcvm_fleet_prod_{n}" for n in names))
        r = [["us-east-1:fcvm-fleet-renders"], [f"us-east-1:{s}" for s in SUBNETS[:5]]]
        s = [["us-east-1:fcvm-fleet-starts"], [f"us-east-1:{s}" for s in SUBNETS[:4]]]
        self.assertEqual(given(), [*r, *s, ["fcvm-fleet-renders", "fcvm-fleet-starts"]])
        self.assertEqual(given(starts=False), [*r, [], [], ["fcvm-fleet-renders"]])
        self.assertEqual(given(pages=False), [[], [], *s, ["fcvm-fleet-starts"]])
        self.assertEqual(given(renders=False, starts=False), [[], [], [], [], []])

    def test_the_grants_are_stagings_in_prods_one_region(self):
        # The same statements, whatever their order, and nothing outside us-east-1.
        staging = {s["Sid"]: s for s in render()["classes"]["Statement"]}
        prod = {s["Sid"]: s for s in self.both["classes"]["Statement"]}
        self.assertEqual(set(prod), set(staging))
        for sid in prod:
            self.assertEqual((prod[sid]["Effect"], prod[sid]["Action"], prod[sid].get("Condition", {}).keys()),
                             (staging[sid]["Effect"], staging[sid]["Action"], staging[sid].get("Condition", {}).keys()), sid)
        self.assertNotRegex(json.dumps(self.both["classes"]), r"us-(east|west)-2")


if __name__ == "__main__":
    unittest.main(buffer=True)
