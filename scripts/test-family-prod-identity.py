#!/usr/bin/env python3
"""family-prod-identity.tf, scripts/family-identity-prod-key.sh and scripts/family-prod-directory-access.sh: off unless switched on,
a deploy token for one Worker, the sign-in before the address, two public documents, a signing key stored once and never shown, a
token each for production's server and website, and the app's addresses one by one. Offline, with stand-ins for curl, aws,
terraform and npx; it needs node and jq. Run: python3 -S -B scripts/test-family-prod-identity.py"""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CODE = "\n".join(line for line in (ROOT / "family-prod-identity.tf").read_text().splitlines() if not line.lstrip().startswith("#"))
SCRIPT = ROOT / "scripts/family-identity-prod-key.sh"
LOADER = ROOT / "scripts/family-prod-directory-access.sh"
CALLERS = "local.family_prod_identity_callers_on"

ONE = "local.family_prod_identity_on"
ADDRESS = "local.family_prod_identity_address"
BOTH_ENVIRONMENTS = "var.family_prod_identity_enabled ? local.family_prod_identity_environments : toset([])"
ADDRESS_ENVIRONMENTS = "local.family_prod_identity_address_environments"

# every resource and data source, and what makes it none while its switch is off
EXPECTED = {
    ("resource", "cloudflare_worker", "family_prod_identity"): ("count", ONE),
    ("data", "cloudflare_account_api_token_permission_groups_list", "family_prod_identity"): ("count", ONE),
    ("resource", "cloudflare_account_token", "family_prod_identity_deploy"): ("count", ONE),
    ("resource", "github_actions_environment_secret", "family_prod_identity_deploy_token"): ("count", ONE),
    ("resource", "github_actions_environment_variable", "family_prod_identity_account_id"): ("for_each", BOTH_ENVIRONMENTS),
    ("resource", "cloudflare_zero_trust_access_service_token", "family_prod_identity"): ("for_each", ADDRESS_ENVIRONMENTS),
    ("resource", "cloudflare_zero_trust_access_policy", "family_prod_identity_token"): ("for_each", ADDRESS_ENVIRONMENTS),
    ("resource", "cloudflare_zero_trust_access_application", "family_prod_identity_host"): ("count", ADDRESS),
    ("resource", "cloudflare_workers_script_subdomain", "family_prod_identity"): ("count", ADDRESS),
    ("resource", "cloudflare_workers_custom_domain", "family_prod_identity"): ("count", ADDRESS),
    ("resource", "cloudflare_zero_trust_access_policy", "family_prod_identity_federation"): ("count", ADDRESS),
    ("resource", "cloudflare_zero_trust_access_application", "family_prod_identity_federation"): ("count", ADDRESS),
    ("resource", "github_actions_environment_secret", "family_prod_identity_access_client_id"): ("for_each", ADDRESS_ENVIRONMENTS),
    ("resource", "github_actions_environment_secret", "family_prod_identity_access_client_secret"): ("for_each", ADDRESS_ENVIRONMENTS),
    ("resource", "github_actions_environment_variable", "family_prod_identity_workers_subdomain"): ("count", ONE),
    ("data", "cloudflare_zero_trust_access_policy", "family_prod_identity_given"): ("for_each", "var.family_prod_identity_address_enabled ? toset(var.family_prod_identity_access_policy_ids) : toset([])"),
    ("resource", "github_actions_environment_variable", "family_prod_identity_routed"): ("for_each", ADDRESS_ENVIRONMENTS),
    ("resource", "aws_secretsmanager_secret", "family_prod_identity_spare_keys"): ("count", ONE),
    ("resource", "aws_secretsmanager_secret_policy", "family_prod_identity_spare_keys"): ("count", ONE),
    ("resource", "cloudflare_zero_trust_access_service_token", "family_prod_identity_caller"): ("for_each", CALLERS),
    ("resource", "cloudflare_zero_trust_access_policy", "family_prod_identity_caller"): ("for_each", CALLERS),
    ("resource", "aws_secretsmanager_secret", "family_prod_identity_caller"): ("for_each", CALLERS),
    ("resource", "aws_secretsmanager_secret_policy", "family_prod_identity_caller"): ("for_each", CALLERS),
    ("resource", "aws_secretsmanager_secret_version", "family_prod_identity_caller"): ("for_each", CALLERS),
    ("resource", "cloudflare_zero_trust_access_policy", "family_prod_identity_app"): ("count", "length(var.family_prod_identity_app_paths) > 0 ? 1 : 0"),
    ("resource", "cloudflare_zero_trust_access_application", "family_prod_identity_app"): ("for_each", "toset(var.family_prod_identity_app_paths)"),
}

BLOCKS = {m.group(1, 2, 3): m.group(4) for m in re.finditer(r'^(resource|data) "(\w+)" "(\w+)" \{\n(.*?)^\}', CODE, re.M | re.S)}


def block(kind, name, of="resource"):
    return BLOCKS[(of, kind, name)]


def variable(name):
    return re.search(r'^variable "%s" \{\n(.*?)^\}' % name, CODE, re.M | re.S)[1]


def depends(body):
    found = re.search(r"depends_on\s+= \[(.*?)\]", body, re.S)
    return [item.strip() for item in found[1].split(",") if item.strip()]


class Switches(unittest.TestCase):
    def test_all_are_off_and_each_needs_the_one_before(self):
        self.assertIn("!var.family_prod_identity_callers_enabled || var.family_prod_identity_address_enabled", variable("family_prod_identity_callers_enabled"))
        self.assertIn("length(var.family_prod_identity_app_paths) == 0 || var.family_prod_identity_address_enabled", variable("family_prod_identity_app_paths"))
        for name in ("family_prod_identity_enabled", "family_prod_identity_address_enabled", "family_prod_identity_callers_enabled"):
            self.assertRegex(variable(name), r"default\s+= false\n")
        self.assertIn("!var.family_prod_identity_address_enabled || var.family_prod_identity_enabled", variable("family_prod_identity_address_enabled"))

    def test_every_resource_and_data_source_is_none_while_off(self):
        self.assertEqual(len(re.findall(r"^(?:resource|data|module|import|removed|moved|ephemeral|provider) ", CODE, re.M)), len(EXPECTED))
        self.assertEqual(re.findall(r'^output "(\w+)"', CODE, re.M), ["family_prod_identity_deploy_token", "family_prod_identity_account_id", "family_prod_identity_server_secret"])
        self.assertIn("value = var.family_prod_identity_callers_enabled ? local.family_prod_identity_server_secret : null\n", CODE)
        self.assertIn("for name, caller in local.family_prod_identity_callers : name => caller if var.family_prod_identity_callers_enabled }", CODE)
        self.assertIn("!var.family_prod_identity_enabled || timecmp(", CODE)
        self.assertEqual(set(BLOCKS), set(EXPECTED))
        for key, (how, by) in EXPECTED.items():
            self.assertRegex(BLOCKS[key], r"\A  %s\s+= %s\n" % (how, re.escape(by)), key)
        for line in (
            "family_prod_identity_on      = var.family_prod_identity_enabled ? 1 : 0",
            "family_prod_identity_address = var.family_prod_identity_address_enabled ? 1 : 0",
            "family_prod_identity_address_environments = var.family_prod_identity_address_enabled ? local.family_prod_identity_environments : toset([])",
        ):
            self.assertIn(line, CODE)

    def test_nothing_is_filled_in_and_a_missing_value_stops_the_plan(self):
        first, second = "!var.family_prod_identity_enabled || ", "!var.family_prod_identity_address_enabled || "
        for name, needed_by in (("account_id", first), ("zone_id", first), ("domain", first), ("editor_permission_group_id", first),
                                ("access_policy_ids", second), ("workers_subdomain", first)):
            body = variable("family_prod_identity_" + name)
            self.assertRegex(body, r"default\s+= null\n", name)
            self.assertRegex(body, r"condition\s+= %s.*var\.family_prod_identity_%s" % (re.escape(needed_by), name), name)
            self.assertIn(f"Set family_prod_identity_{name}:", body)
        self.assertIn("length(var.family_prod_identity_access_policy_ids) > 0", variable("family_prod_identity_access_policy_ids"))
        self.assertIn("length(trimspace(id)) > 0", variable("family_prod_identity_access_policy_ids"))
        self.assertNotRegex(CODE.replace("workers.dev", ""), r"[0-9a-f]{32}|[\w-]+\.(dev|com|net|org|app)\b|@")


class WorkerAndToken(unittest.TestCase):
    def test_the_worker_is_empty_with_no_url_and_stays(self):
        worker = block("cloudflare_worker", "family_prod_identity")
        self.assertIn('family_prod_identity_worker = "family-identity"', CODE)
        self.assertRegex(worker, r"name\s+= local\.family_prod_identity_worker\n")
        self.assertRegex(worker, r"subdomain = \{\n\s+enabled\s+= false\n\s+previews_enabled = false\n")
        self.assertRegex(worker, r"prevent_destroy = true\n")
        self.assertIn("ignore_changes  = [logpush, observability, subdomain, tags, tail_consumers]", worker)
        self.assertNotRegex(CODE, r'"cloudflare_workers_(script|version|deployment|route|cron_trigger|secret)"')

    def test_the_token_reaches_the_one_worker_with_one_permission(self):
        token = block("cloudflare_account_token", "family_prod_identity_deploy")
        self.assertEqual(len(re.findall('"cloudflare_account_token"', CODE)), 1)
        self.assertEqual(len(re.findall(r"effect\s+=", token)), 1)
        self.assertIn("permission_groups = [{ id = var.family_prod_identity_editor_permission_group_id }]\n", token)
        resources = re.search(r"resources = jsonencode\(\{(.*?)\n    \}\)", token, re.S)[1]
        self.assertEqual([line.strip() for line in resources.strip().splitlines()], [
            '"com.cloudflare.api.account.${var.family_prod_identity_account_id}" = {',
            '"com.cloudflare.edge.worker.script.${cloudflare_worker.family_prod_identity[0].id}" = "*"',
            "}",
        ])

    def test_it_is_for_this_repository_s_account_alone_and_the_token_ends(self):
        self.assertIn("!var.family_prod_identity_enabled || var.family_prod_identity_account_id == var.cloudflare_account_id", variable("family_prod_identity_account_id"))
        token = block("cloudflare_account_token", "family_prod_identity_deploy")
        self.assertRegex(token, r"expires_on = local\.family_prod_identity_deploy_expires\n")
        self.assertRegex(CODE, r'family_prod_identity_deploy_expires = "20\d\d-\d\d-\d\dT00:00:00Z"')
        output = re.search(r'^output "family_prod_identity_deploy_token" \{\n(.*?)^\}', CODE, re.M | re.S)[1]
        self.assertIn("sensitive = true", output)

    def test_the_permission_group_is_checked_by_name(self):
        token = block("cloudflare_account_token", "family_prod_identity_deploy")
        self.assertIn("length(local.family_prod_identity_editor_group_names) == 1", token)
        self.assertIn('!strcontains(lower(name), "read")', token)
        self.assertIn("if g.id == var.family_prod_identity_editor_permission_group_id", CODE)
        pattern = re.compile(re.search(r'can\(regex\("(.*?)", name\)\)', token)[1])
        self.assertTrue(pattern.search("Individual Workers Example Write"))
        for name in ("Individual Workers Metadata Read-Only", "Workers Scripts Write", "Account Settings Write", "Individual Workers Example Read"):
            self.assertFalse(pattern.search(name), name)

    def test_who_gets_the_token_and_the_account(self):
        secret = block("github_actions_environment_secret", "family_prod_identity_deploy_token")
        self.assertIn("family_prod[local.family_prod_identity_deploy_environment]", secret)
        self.assertIn('family_prod_identity_deploy_environment = "family-identity-prod"\n', CODE)
        self.assertIn('family_prod_identity_look_environment   = "family-identity-prod-look"\n', CODE)
        self.assertRegex(secret, r'secret_name\s+= "FAMILY_IDENTITY_PROD_DEPLOY_TOKEN"')
        self.assertEqual(CODE.count("cloudflare_account_token.family_prod_identity_deploy[0].value"), 1)
        self.assertIn('"FAMILY_IDENTITY_PROD_ACCOUNT_ID"', block("github_actions_environment_variable", "family_prod_identity_account_id"))


class Address(unittest.TestCase):
    def test_the_sign_in_then_the_domain_then_the_two_paths(self):
        domain = block("cloudflare_workers_custom_domain", "family_prod_identity")
        self.assertEqual(depends(domain), ["cloudflare_zero_trust_access_application.family_prod_identity_host",
                                           "cloudflare_workers_script_subdomain.family_prod_identity"])
        self.assertEqual(depends(block("cloudflare_zero_trust_access_application", "family_prod_identity_federation")),
                         ["cloudflare_workers_custom_domain.family_prod_identity"])
        self.assertIn('family_prod_identity_hostname = try("family-identity.${var.family_prod_identity_domain}", null)', CODE)
        for body in (domain, block("cloudflare_zero_trust_access_application", "family_prod_identity_host")):
            self.assertRegex(body, r"prevent_destroy = true\n")
        subdomain = block("cloudflare_workers_script_subdomain", "family_prod_identity")
        self.assertRegex(subdomain, r"\n  enabled\s+= false\n  previews_enabled = false\n")

    def test_the_host_admits_the_given_policies_and_two_different_tokens(self):
        host = block("cloudflare_zero_trust_access_application", "family_prod_identity_host")
        self.assertRegex(host, r"domain\s+= local\.family_prod_identity_hostname\n")
        self.assertIn('destinations     = [{ type = "public", uri = local.family_prod_identity_hostname }]', host)
        self.assertIn("var.family_prod_identity_access_policy_ids,\n", host)
        self.assertIn("for environment in local.family_prod_identity_environments : cloudflare_zero_trust_access_policy.family_prod_identity_token[environment].id", host)
        self.assertIn("family_prod_identity_environments       = toset([local.family_prod_identity_deploy_environment, local.family_prod_identity_look_environment])", CODE)
        token = block("cloudflare_zero_trust_access_service_token", "family_prod_identity")
        self.assertRegex(token, r"name\s+= each\.value\n")
        self.assertIn("token_id = cloudflare_zero_trust_access_service_token.family_prod_identity[each.value].id",
                      block("cloudflare_zero_trust_access_policy", "family_prod_identity_token"))
        for suffix, value in (("client_id", "client_id"), ("client_secret", "client_secret")):
            secret = block("github_actions_environment_secret", "family_prod_identity_access_" + suffix)
            self.assertIn(f'"FAMILY_IDENTITY_PROD_ACCESS_{suffix.upper()}"', secret)
            self.assertIn("family_prod[each.value].environment", secret)
            self.assertIn(f"cloudflare_zero_trust_access_service_token.family_prod_identity[each.value].{value}\n", secret)

    def test_a_given_policy_that_lets_everybody_by_is_refused(self):
        host = block("cloudflare_zero_trust_access_application", "family_prod_identity_host")
        self.assertIn('contains(["allow", "non_identity"], given.decision)', host)
        self.assertIn("data.cloudflare_zero_trust_access_policy.family_prod_identity_given", host)

    def test_only_the_two_documents_have_no_sign_in(self):
        paths = re.search(r"family_prod_identity_public_paths = \[(.*?)\]", CODE, re.S)[1]
        self.assertEqual(re.findall(r'"([^"]+)"', paths), ["aws-federation/.well-known/jwks.json", "aws-federation/.well-known/openid-configuration"])
        # these two, and the app's addresses, none until named
        self.assertEqual(len(re.findall(r'"bypass"', CODE)), 2)
        self.assertEqual(len(re.findall(r"everyone", CODE)), 2)
        self.assertEqual(CODE.count("cloudflare_zero_trust_access_policy.family_prod_identity_federation[0].id"), 1)
        public = block("cloudflare_zero_trust_access_application", "family_prod_identity_federation")
        self.assertIn('domain       = "${local.family_prod_identity_hostname}/${local.family_prod_identity_public_paths[0]}"', public)
        self.assertIn('destinations = [for path in local.family_prod_identity_public_paths : { type = "public", uri = "${local.family_prod_identity_hostname}/${path}" }]', public)
        # no wildcard in any name the sign-in covers or leaves out
        for name in ("family_prod_identity_host", "family_prod_identity_federation"):
            self.assertNotIn("*", block("cloudflare_zero_trust_access_application", name))

    def test_the_jobs_hear_of_the_address_after_it_is_there(self):
        routed = block("github_actions_environment_variable", "family_prod_identity_routed")
        self.assertRegex(routed, r'variable_name = "FAMILY_IDENTITY_PROD_ROUTED"\n\s+value\s+= "yes"\n')
        for needed in ("cloudflare_workers_custom_domain.family_prod_identity", "cloudflare_zero_trust_access_application.family_prod_identity_federation"):
            self.assertIn(needed, depends(routed))
        subdomain = block("github_actions_environment_variable", "family_prod_identity_workers_subdomain")
        self.assertIn('"FAMILY_IDENTITY_PROD_WORKERS_SUBDOMAIN"', subdomain)
        self.assertIn("family_prod[local.family_prod_identity_look_environment]", subdomain)
        self.assertIn("value         = var.family_prod_identity_workers_subdomain\n", subdomain)
        self.assertRegex(subdomain, r"count\s+= local\.family_prod_identity_on\n")


class Callers(unittest.TestCase):
    def test_two_tokens_of_their_own_admitted_to_the_host(self):
        callers = re.findall(r'^    (\w+) += \{ token = "([^"]+)", record = "([^"]+)" \}$', CODE, re.M)
        self.assertEqual(callers, [("server", "family-prod-server-directory", "family-prod/directory-access"),
                                   ("website", "family-prod-website-directory", "workers-prod/family-web/terraform")])
        self.assertEqual(len({token for _, token, _ in callers}), 2)
        self.assertRegex(block("cloudflare_zero_trust_access_service_token", "family_prod_identity_caller"), r"name\s+= each\.value\.token\n")
        policy = block("cloudflare_zero_trust_access_policy", "family_prod_identity_caller")
        self.assertRegex(policy, r'decision\s+= "non_identity"')
        self.assertIn("token_id = cloudflare_zero_trust_access_service_token.family_prod_identity_caller[each.key].id", policy)
        self.assertIn("[for policy in cloudflare_zero_trust_access_policy.family_prod_identity_caller : policy.id],",
                      block("cloudflare_zero_trust_access_application", "family_prod_identity_host"))
        self.assertIn('timeadd(token.expires_at, "-1440h")', CODE)

    def test_each_record_holds_its_own_token_and_is_closed_first(self):
        self.assertRegex(block("aws_secretsmanager_secret", "family_prod_identity_caller"), r"name\s+= each\.value\.record\n")
        self.assertIn('Effect    = "Deny"', block("aws_secretsmanager_secret_policy", "family_prod_identity_caller"))
        self.assertIn('"aws:PrincipalArn" = local.games_mp_admin_principals', block("aws_secretsmanager_secret_policy", "family_prod_identity_caller"))
        version = block("aws_secretsmanager_secret_version", "family_prod_identity_caller")
        self.assertEqual(re.findall(r"(FAMILY_DIRECTORY_ACCESS_\w+)\s+= cloudflare_zero_trust_access_service_token\.family_prod_identity_caller\[each\.key\]\.(\w+)", version),
                         [("FAMILY_DIRECTORY_ACCESS_ID", "client_id"), ("FAMILY_DIRECTORY_ACCESS_SECRET", "client_secret")])
        self.assertEqual(depends(version), ["aws_secretsmanager_secret_policy.family_prod_identity_caller"])
        self.assertIn('family_prod_identity_server_secret = "constellation/prod/family-directory-access"\n', CODE)


class AppPaths(unittest.TestCase):
    def test_only_single_addresses_under_the_apps_are_taken(self):
        body = variable("family_prod_identity_app_paths")
        pattern = re.compile(re.search(r'can\(regex\("(.*?)", path\)\)', body)[1])
        for path in ("v1/app/signin-nonce", "v1/app/me", "v1/app/a_b-c"):
            self.assertTrue(pattern.search(path), path)
        for path in ("v1/app", "v1/app/", "v1/appx/me", "v1/family", "/v1/app/me", "v1/app/*", "v1/app/me*", "v1/app/..", "v1/app/../family",
                     "v1/app/me/", "v1/app/a/b", "v1/app//me", "v1/app/a.b", "v1/app/a?b", "v1/app/%2e%2e", ""):
            self.assertFalse(pattern.search(path), path)

    def test_one_application_for_each_path_after_the_address(self):
        app = block("cloudflare_zero_trust_access_application", "family_prod_identity_app")
        self.assertRegex(app, r'domain\s+= "\$\{local\.family_prod_identity_hostname\}/\$\{each\.value\}"\n')
        self.assertIn('destinations = [{ type = "public", uri = "${local.family_prod_identity_hostname}/${each.value}" }]', app)
        self.assertIn("cloudflare_zero_trust_access_policy.family_prod_identity_app[0].id", app)
        self.assertEqual(CODE.count("cloudflare_zero_trust_access_policy.family_prod_identity_app[0].id"), 1)
        self.assertEqual(depends(app), ["cloudflare_workers_custom_domain.family_prod_identity"])

    def test_only_what_the_owner_agreed_to_for_production_is_opened(self):
        app = block("cloudflare_zero_trust_access_application", "family_prod_identity_app")
        self.assertRegex(app, r"precondition \{\s+condition\s+= contains\(local\.family_prod_identity_agreed_paths, each\.value\)\n")
        names = lambda text: [name.removeprefix("v1/app/") for name in re.findall(r'"([^"]+)"', text)]
        start = "signin-nonce signin-code-ask signin-code-use signup refresh signout me tokens household-new household-family household-read keys".split()
        self.assertEqual(names(re.search(r"default = \[\n(.*?)\n  \]\n", variable("family_prod_identity_app_paths"), re.S)[1]), start)
        agreed = names(re.search(r"\n  family_prod_identity_agreed_paths = \[\n(.*?)\n  \]\n", CODE, re.S)[1])
        self.assertEqual(agreed[:12], start)
        self.assertEqual(len(set(agreed)), 31)
        # what stays shut, whatever else opens
        self.assertFalse({"signin-provider", "person-role", "notices", "invite-approve"} & set(agreed))
        self.assertNotIn("*", app)


AWS = f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
here, a = Path(os.environ["STAND_IN"]), sys.argv[1:]
session = os.environ.get("AWS_ACCESS_KEY_ID", "-")
open(here / "log", "a").write(session + " " + " ".join(a) + "\\n")
arg = lambda name: a[a.index(name) + 1]
if a[:2] == ["ssm", "get-parameter"]: print(json.dumps({{"account_id": os.environ["FAMILY_ACCOUNT"]}}))
elif a[:2] == ["sts", "assume-role"]: print(os.environ["SESSION"])
elif a[1] == "describe-secret":
    if os.environ.get("MISSING"): sys.exit("An error occurred (ResourceNotFoundException)")
    print(arg("--secret-id"))
elif a[1] == "put-secret-value":
    (here / "put").write_text(sys.stdin.read())
    print(arg("--secret-id"))
elif arg("--secret-id") == "cloudflare-workers-deploy-token": print("example-deploy-token")
elif os.environ["HELD"]: print(os.environ["HELD"])
else: sys.exit("An error occurred (ResourceNotFoundException)")
"""

# The Worker family-web: keeps each call, takes the body of a PUT from the curl config on stdin.
WEB = f"""#!{sys.executable}
import json, os, re, sys
from pathlib import Path
here = Path(os.environ["STAND_IN"])
config = sys.stdin.read()
with open(here / "web-log", "a") as log:
    log.write(json.dumps({{"argv": sys.argv[1:], "config": config, "env": sorted(os.environ)}}) + "\\n")
body = re.search(r'^data-raw = (.*)$', config, re.M)
if os.environ["NO_WORKER"]:
    print(json.dumps({{"success": False, "errors": [{{"code": 10007}}]}}))
elif not body:
    print(json.dumps({{"success": True, "result": []}}))
else:
    sent = json.loads(json.loads(body[1]))
    if sent["name"] == os.environ["REFUSE"]:
        print(json.dumps({{"success": False, "errors": []}}))
    else:
        with open(here / "worker", "a") as worker:
            worker.write(json.dumps(sent) + "\\n")
        print(json.dumps({{"success": True, "result": {{"name": sent["name"]}}}}))
"""

HALVES = {"FAMILY_DIRECTORY_ACCESS_ID": "0123456789abcdef.access", "FAMILY_DIRECTORY_ACCESS_SECRET": "example-half-".ljust(64, "0")}


class Loader(unittest.TestCase):
    """scripts/family-prod-directory-access.sh, run for real against stand-ins."""

    def run_it(self, *args, held=HALVES, **more):
        with tempfile.TemporaryDirectory() as tmp:
            here = Path(tmp)
            for name, text in (("aws", AWS), ("curl", WEB), ("terraform", TERRAFORM)):
                (here / name).write_text(text)
                (here / name).chmod(0o700)
            env = {"STAND_IN": tmp, "HOME": tmp, "PATH": f"{tmp}:{os.environ['PATH']}", "HELD": held if isinstance(held, str) else json.dumps(held),
                   "FAMILY_ACCOUNT": "000000000000", "SESSION": "ASIAFAMILY\tfake-secret\tfake-session", "NO_WORKER": "", "REFUSE": "",
                   "HELD_family_prod_identity_server_secret": "constellation/prod/family-directory-access",
                   "HELD_family_prod_identity_account_id": ACCOUNT, **more}
            r = subprocess.run(["bash", "-x", str(LOADER), *args], capture_output=True, text=True, env=env, timeout=60)
            read = lambda name: (here / name).read_text() if (here / name).exists() else ""
            web = [json.loads(line) for line in read("web-log").splitlines()]
            shown = r.stdout + r.stderr + read("log") + json.dumps([call["argv"] for call in web])
            self.assertFalse(any(half[:10] in shown for half in HALVES.values()), "a half was seen")
            stored = [json.loads(line) for line in read("worker").splitlines()]
            return r, read("put"), stored, read("log").splitlines(), web

    def test_the_server_s_goes_into_production_s_account_alone(self):
        r, put, worker, log, web = self.run_it("server")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((r.stdout.strip(), json.loads(put), worker, web), ("constellation/prod/family-directory-access", HALVES, [], []))
        self.assertIn("--secret-id family-prod/directory-access ", log[0])
        self.assertIn("arn:aws:iam::000000000000:role/FamilyAccountBootstrapRole", "".join(log))
        self.assertEqual([line.split()[0] for line in log if "describe-secret" in line or "put-secret-value" in line], ["ASIAFAMILY", "ASIAFAMILY"])
        self.assertNotIn("create-secret", "".join(log))

    def test_a_secret_that_family_s_stack_has_not_made_is_said_so_and_not_written(self):
        r, put, _, log, _ = self.run_it("server", MISSING="1")
        self.assertEqual((r.returncode, put), (1, ""))
        self.assertIn("is not there in Family's production account", r.stderr)
        self.assertNotIn("put-secret-value", "".join(log))

    def test_the_website_s_goes_to_its_worker_which_has_to_be_there(self):
        r, put, worker, log, web = self.run_it("website")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((put, {one["name"]: one["text"] for one in worker}, {one["type"] for one in worker}), ("", HALVES, {"secret_text"}))
        self.assertIn("--secret-id workers-prod/family-web/terraform ", log[0])
        self.assertNotIn("sts", "".join(log))
        self.assertEqual(len(web), 3)
        for call in web:
            self.assertEqual(call["argv"][-3:], ["--config", "-", f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}/workers/scripts/family-web/secrets"])
            self.assertIn('header = "Authorization: Bearer example-deploy-token"', call["config"])
            self.assertNotIn("JSON", call["env"])
        r, _, worker, _, web = self.run_it("website", NO_WORKER="1")
        self.assertEqual((r.returncode, worker, len(web)), (1, [], 1))

    def test_a_second_half_that_is_refused_is_said(self):
        r, _, worker, _, _ = self.run_it("website", REFUSE="FAMILY_DIRECTORY_ACCESS_SECRET")
        self.assertEqual((r.returncode, [one["name"] for one in worker]), (1, ["FAMILY_DIRECTORY_ACCESS_ID"]))
        self.assertIn("one half may be new and the other old", r.stderr)

    def test_no_tool_is_fetched_and_the_aws_cli_reads_no_file(self):
        text = LOADER.read_text()
        self.assertNotRegex(text, r"\b(npx|npm|wrangler)\b|/tmp")
        self.assertIn("\nexport AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null\n", text)

    def test_anything_but_the_whole_token_stores_nothing(self):
        one, two = HALVES.items()
        for mode in ("server", "website"):
            for held in ("", "{}", "not json", dict([one]), dict([two]), {**HALVES, "OTHER": "x"}, {**HALVES, two[0]: ""}):
                r, put, worker, _, _ = self.run_it(mode, held=held)
                self.assertEqual((r.returncode, put, worker), (1, "", []), (mode, held))
        for case in (dict(SESSION=""), dict(SESSION="None\tNone\tNone"), dict(FAMILY_ACCOUNT="null"), dict(HELD_family_prod_identity_server_secret="")):
            r, put, _, _, _ = self.run_it("server", **case)
            self.assertEqual((r.returncode, put), (1, ""), case)
        for args in ((), ("both",), ("server", "website")):
            self.assertEqual(self.run_it(*args)[0].returncode, 2, args)

    def test_the_script_reads_the_records_that_terraform_writes(self):
        self.assertEqual(re.findall(r"^  \w+:1\) FROM=(\S+) ;;$", LOADER.read_text(), re.M), re.findall(r'record = "([^"]+)"', CODE))


# Records what it was given, and answers from the test's file: a list of [exit status, body], one for each call.
CURL = f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
here = Path(os.environ["STAND_IN"])
n = len(list(here.glob("call-*")))
(here / f"call-{{n}}").write_text(json.dumps({{"argv": sys.argv[1:], "stdin": sys.stdin.read(), "env": dict(os.environ)}}))
status, body = json.loads((here / "answers").read_text())[n]
sys.stdout.write(body)
sys.exit(status)
"""

TERRAFORM = f"""#!{sys.executable}
import os, sys
assert sys.argv[1:3] == ["output", "-raw"]
value = os.environ.get("HELD_" + sys.argv[3])
if value is None:
    sys.exit(1)
sys.stdout.write(value)
"""

ACCOUNT, TOKEN = "a" * 32, "example-api-token"
NAME = "AWS_FEDERATION_SIGNING_KEYS"
URL = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}/workers/scripts/family-identity/secrets"


def ok(result):
    return [0, json.dumps({"success": True, "errors": [], "result": result})]


ABSENT = ok([{"name": "OTHER", "type": "secret_text"}])
STORED = ok({"name": NAME, "type": "secret_text"})


def settings(stdin):
    """curl's config as the script writes it: `name = "value"` lines."""
    found = {}
    for line in stdin.splitlines():
        name, value = re.fullmatch(r'([\w-]+) = "((?:[^"\\]|\\.)*)"', line).groups()
        found.setdefault(name, []).append(re.sub(r"\\(.)", r"\1", value))
    return found


class KeyScript(unittest.TestCase):
    def run_script(self, *answers, env=None, args=()):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "bin").mkdir()
            (tmp / "cwd").mkdir()
            (tmp / "bin/curl").write_text(CURL)
            (tmp / "bin/curl").chmod(0o755)
            (tmp / "bin/terraform").write_text(TERRAFORM)
            (tmp / "bin/terraform").chmod(0o755)
            (tmp / "answers").write_text(json.dumps(answers))
            environment = {"PATH": f"{tmp / 'bin'}:{Path(shutil.which('node')).parent}:/usr/bin:/bin", "HOME": str(tmp / "cwd"),
                           "TMPDIR": str(tmp / "cwd"), "STAND_IN": str(tmp), "HELD_family_prod_identity_deploy_token": TOKEN, "HELD_family_prod_identity_account_id": ACCOUNT}
            environment.update(env or {})
            done = subprocess.run(["bash", "-x", str(SCRIPT), *args], cwd=tmp / "cwd", env=environment, capture_output=True, text=True, timeout=120)
            calls = [json.loads((tmp / f"call-{n}").read_text()) for n in range(len(list(tmp.glob("call-*"))))]
            self.assertEqual(list((tmp / "cwd").iterdir()), [], "the script wrote a file")
            return done, calls

    def sent(self, call):
        return json.loads(settings(call["stdin"])["data-raw"][0])

    def check_calls(self, calls):
        for call in calls:
            self.assertEqual(call["argv"], ["-q", "--proto", "=https", "--max-time", "30", "--silent", "--show-error", "--config", "-", URL])
            self.assertEqual(settings(call["stdin"])["header"][0], f"Authorization: Bearer {TOKEN}")

    def test_an_absent_secret_is_stored_and_the_key_is_nowhere_else(self):
        done, calls = self.run_script(ABSENT, STORED)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.check_calls(calls)
        self.assertEqual(len(calls), 2)
        self.assertEqual(set(settings(calls[0]["stdin"])), {"header"})
        self.assertEqual(settings(calls[1]["stdin"])["request"], ["PUT"])
        self.assertIn("Content-Type: application/json", settings(calls[1]["stdin"])["header"])
        body = self.sent(calls[1])
        self.assertEqual((list(body), body["name"], body["type"]), (["name", "text", "type"], NAME, "secret_text"))
        (key,) = json.loads(body["text"])
        self.assertEqual(list(key), ["kid", "jwk"])
        self.assertRegex(key["kid"], r"^family-prod-\d{4}-\d{2}-\d{2}$")
        self.assertEqual(list(key["jwk"]), ["kty", "crv", "x", "y", "d"])
        self.assertEqual((key["jwk"]["kty"], key["jwk"]["crv"], len(key["jwk"]["d"])), ("EC", "P-256", 43))
        private = key["jwk"]["d"]
        for text in (done.stdout, done.stderr, *(json.dumps([c["argv"], c["env"]]) for c in calls), calls[0]["stdin"]):
            self.assertNotIn("bin/terraform", text)
            self.assertNotIn(private, text)
        self.assertNotIn(TOKEN, done.stdout + done.stderr + json.dumps([c["argv"] for c in calls]))
        # a new key each time
        _, again = self.run_script(ABSENT, STORED)
        self.assertNotEqual(json.loads(self.sent(again[1])["text"])[0]["jwk"]["d"], private)

    def test_a_secret_that_is_there_is_left_alone(self):
        done, calls = self.run_script(ok([{"name": NAME, "type": "secret_text"}]), STORED)
        self.assertEqual(done.returncode, 1)
        self.assertIn("already has", done.stderr)
        self.assertEqual(len(calls), 1)

    def test_it_refuses_when_it_cannot_tell(self):
        for answer in ([7, ""], [28, ABSENT[1]], [0, ""], [0, "<html>"], [0, "null"], [0, json.dumps({"result": []})],
                       [0, json.dumps({"success": False, "errors": [{"code": 10007, "message": "example"}], "result": []})],
                       ok(None), ok({}), ok([{"type": "secret_text"}]), ok([None])):
            done, calls = self.run_script(answer, STORED)
            self.assertEqual(done.returncode, 1, answer)
            self.assertIn("nothing was made", done.stderr, answer)
            self.assertEqual(len(calls), 1, answer)

    def test_a_put_that_is_not_plainly_done_is_not_called_done(self):
        for answer in ([7, ""], [28, STORED[1]], [0, ""], [0, json.dumps({"success": False, "errors": [{"code": 10000}]})], ok([]), ok(None)):
            done, _ = self.run_script(ABSENT, answer)
            self.assertEqual(done.returncode, 1, answer)
            self.assertIn("may or may not", done.stderr, answer)
            self.assertNotIn("now has", done.stdout, answer)

    def test_without_a_token_of_terraforms_or_with_another_argument_nothing_is_asked(self):
        for env, args in (({"HELD_family_prod_identity_deploy_token": ""}, ()), ({"HELD_family_prod_identity_account_id": ""}, ()),
                          ({"HELD_family_prod_identity_account_id": "../x"}, ()), ({"HELD_family_prod_identity_deploy_token": 'a"\nurl = "x'}, ()),
                          ({}, ("anew",)), ({}, ("refused",)), ({}, ("refused", "family-identity")), ({}, ("refused", "../x"))):
            done, calls = self.run_script(ABSENT, STORED, env=env, args=args)
            self.assertNotEqual(done.returncode, 0, (env, args))
            self.assertEqual(calls, [], (env, args))
        # a token in the caller's environment is not taken: Terraform's is
        done, calls = self.run_script(ABSENT, STORED, env={"CLOUDFLARE_API_TOKEN": "another-token"})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.check_calls(calls)

    def test_refused_wants_both_the_reading_and_the_change_refused(self):
        for read, write, refused in (("403", "403", True), ("401", "403", True), ("200", "403", False), ("403", "200", False), ("404", "404", False), ("000", "000", False)):
            done, calls = self.run_script([0, read], [0, write], args=("refused", "other-worker"))
            self.assertEqual(done.returncode == 0, refused, (read, write, done.stdout, done.stderr))
            self.assertEqual(len(calls), 2)
            base = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}/workers/scripts/other-worker"
            self.assertEqual(calls[0]["argv"][-1], base + "/secrets")
            self.assertEqual(calls[1]["argv"][-6:], ["--request", "PATCH", "--header", "Content-Type: application/json", "--data-raw", "{}", base + "/script-settings"][-6:])
            self.assertNotIn(TOKEN, json.dumps([c["argv"] for c in calls]))


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
