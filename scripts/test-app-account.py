#!/usr/bin/env python3
"""Offline checks for modules/app-account (one member account per app, ejc3/constellation docs/APP-ACCOUNTS.md) and its
first caller, family-account.tf, and for modules/app-stage-host (the staging host's Cloudflare half): as
test-astryx-account.py pins Astryx. The account is never closed or replaced by
Terraform; its OU is fenced to one region; one exact apply role trusts fcvm-arm (pinned) and the owner's container only,
and member containers cannot read its pointer; state is for the appliers; on Cloudflare only the sign-in path is behind
Access (checked again at the connector), the API gets exactly its own paths, zero-cache the rest, and the API's
/family/zero/* (zero-cache's calls on the task's localhost) is never routed."""

from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parent.parent
MOD = ROOT / "modules" / "app-account"
ACCOUNT = (MOD / "account.tf").read_text()
STAGE = (MOD / "stage.tf").read_text()
HOST_MOD = ROOT / "modules" / "app-stage-host"
HOST = (HOST_MOD / "stage.tf").read_text()
HOST_VARS = (HOST_MOD / "variables.tf").read_text()
HOST_OUT = (HOST_MOD / "outputs.tf").read_text()
EMAIL = (MOD / "email.tf").read_text()
VARS = (MOD / "variables.tf").read_text()
OUT = (MOD / "outputs.tf").read_text()
FAMILY = (ROOT / "family-account.tf").read_text()
PRODUCTION = (ROOT / "family-production-accounts.tf").read_text()
AUDIT = (ROOT / "security-monitoring.tf").read_text()
CONST = (ROOT / "constellation-account.tf").read_text()
PARITY = (ROOT / "nextjs-dev-fcvm-parity.tf").read_text()
CT = (ROOT / "nextjs-ct-user-data.tf").read_text()
PEOPLE = (ROOT / "people.tf").read_text()


def block(header, text):
    start = text.index(header)
    depth = 0
    for i in range(text.index("{", start), len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    raise AssertionError(header)


def family_setting(name):
    m = re.search(rf'^\s*{name}\s*=\s*"([^"]+)"', FAMILY, re.M)
    if not m:
        raise AssertionError(name)
    return m.group(1)


class AccountTests(unittest.TestCase):
    def test_the_account_is_never_closed_or_replaced_by_terraform(self):
        account = block('resource "aws_organizations_account" "this"', ACCOUNT)
        self.assertIn("close_on_deletion          = false", account)
        self.assertIn("prevent_destroy = true", account)
        self.assertIn('iam_user_access_to_billing = "DENY"', account)
        self.assertIn("parent_id                  = aws_organizations_organizational_unit.this.id", account)

    def test_its_root_address_comes_from_people_addresses_and_is_never_written(self):
        self.assertIn("family_account_email        = nonsensitive(local.people.family_account)", PEOPLE)
        self.assertIn("can(local.people.family_account)", PEOPLE)
        self.assertRegex(FAMILY, r"\n  email\s+= local\.family_account_email\n")
        self.assertIn("sensitive   = true", block('variable "email"', VARS))
        for text in (ACCOUNT, STAGE, VARS, OUT, HOST, HOST_VARS, HOST_OUT, FAMILY):
            self.assertNotRegex(text, r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[a-z]{2,}")

    def test_the_provider_goes_through_the_access_role_of_that_account(self):
        prov = block('provider "aws" {\n  alias  = "family"', FAMILY)
        self.assertIn('role_arn = "arn:aws:iam::${module.family_account.account_id}:role/OrganizationAccountAccessRole"', prov)
        self.assertIn("aws.app = aws.family", FAMILY)

    def test_the_guardrail_scp_follows_the_organization_resource(self):
        # The root id from the resource, not the data source: the SCP follows the policy types being enabled.
        self.assertIn("organization_root_id = aws_organizations_organization.security.roots[0].id", FAMILY)


class GuardrailTests(unittest.TestCase):
    def test_region_leave_and_iam_users_are_denied_on_the_apps_ou_only(self):
        policy = block('resource "aws_organizations_policy" "guardrails"', ACCOUNT)
        for sid in ("DenyOutsideTheAppsRegion", "DenyLeavingTheOrganization", "DenyIamUsersAndKeys", "DenyBucketsOutsideTheAppsRegion"):
            self.assertIn(f'Sid       = "{sid}"' if sid == "DenyOutsideTheAppsRegion" else f'Sid      = "{sid}"', policy)
        # dynamodb:* leaves this statement only where second_region_tables takes it back for all but the named tables
        # (tests/policies.tftest.hcl renders both shapes exactly)
        self.assertIn('NotAction = concat(var.global_actions, var.second_region_tables == null ? [] : ["dynamodb:*"])', policy)
        self.assertIn('Condition = { StringNotEquals = { "aws:RequestedRegion" = local.allowed_regions } }', policy)
        self.assertRegex(ACCOUNT, r"allowed_regions\s+= var\.recovery == null \? \[var\.region\]")
        self.assertNotRegex(FAMILY, r"\brecovery\s*=")
        self.assertIn('Action   = ["iam:CreateUser", "iam:CreateAccessKey", "iam:CreateLoginProfile", "iam:UpdateLoginProfile"]', policy)
        attach = block('resource "aws_organizations_policy_attachment" "guardrails"', ACCOUNT)
        self.assertIn("target_id = aws_organizations_organizational_unit.this.id", attach)
        self.assertIn("global_actions       = local.dolphin_region_scp_global_actions", FAMILY)


class ApplyRoleTests(unittest.TestCase):
    def test_the_apply_role_trusts_only_fcvm_arm_pinned_and_the_owners_container(self):
        role = block('resource "aws_iam_role" "terraform"', ACCOUNT)
        trust = block('apply_trust = jsonencode(', ACCOUNT)
        self.assertEqual(trust.count("sts:AssumeRole"), 2)
        self.assertIn("Principal = { AWS = var.appliers.pinned_role_arn }", trust)
        self.assertIn('Condition = { StringEquals = { "ec2:SourceInstanceARN" = local.applier_instances } }', trust)
        self.assertIn("jsonencode(var.appliers.applier_instance_arn)", ACCOUNT)
        self.assertIn("Principal = { AWS = var.appliers.nextjs_dev_role_arn }", trust)
        self.assertIn("assume_role_policy   = local.apply_trust", role)
        self.assertIn("max_session_duration = 3600", role)
        self.assertIn("provider             = aws.app", role)
        self.assertIn("pinned_role_arn      = aws_iam_role.dev_server.arn", FAMILY)
        self.assertIn("applier_instance_arn = local.constellation_applier_instance_arn", FAMILY)
        self.assertIn("nextjs_dev_role_arn  = aws_iam_role.nextjs_dev.arn", FAMILY)

    def test_fcvm_arms_grants_name_exactly_this_role_and_pointer_with_the_pin(self):
        for sid, resource in (("AssumeTheFamilyApplyRoleOnly", "module.family_account.terraform_role_arn"),
                              ("ReadTheFamilyPointerOnly", "module.family_account.pointer_arn")):
            rest = CONST.split(f'Sid       = "{sid}"', 1)[1].split("}, {", 1)[0]
            self.assertIn(f"Resource  = {resource}", rest)
            self.assertIn('Condition = { StringEquals = { "ec2:SourceInstanceARN" = local.constellation_applier_instance_arn } }', rest)

    def test_the_owners_container_gets_the_role_and_pointer_and_members_do_not(self):
        self.assertIn("Resource = module.family_account.terraform_role_arn", PARITY.split('Sid      = "FamilyApply"', 1)[1].split("}", 1)[0])
        self.assertIn("Resource = module.family_account.pointer_arn", PARITY.split('Sid      = "FamilyPointer"', 1)[1].split("}", 1)[0])
        deny = CT.split('Sid    = "OwnerOnlyApplyPointers"', 1)[1].split("},", 1)[0]
        self.assertIn('Effect = "Deny"', deny)
        self.assertIn("module.family_account.pointer_name", deny)

    def test_nothing_gives_a_dev_box_the_organization_or_the_access_role(self):
        for text in (FAMILY, ACCOUNT, STAGE, HOST):
            self.assertNotIn("organizations:*", text)
        self.assertNotRegex(PARITY + CONST, r"OrganizationAccountAccessRole[^\n]*family")


class StateAndPointerTests(unittest.TestCase):
    def test_state_objects_are_for_the_appliers_only(self):
        policy = block('resource "aws_s3_bucket_policy" "state"', ACCOUNT)
        self.assertIn('Condition = { ArnNotLike = { "aws:PrincipalArn" = [local.terraform_role_arn, local.access_role_arn] } }', policy)
        self.assertIn('Condition = { Bool = { "aws:SecureTransport" = "false" } }', policy)
        self.assertIn("prevent_destroy = true", block('resource "aws_s3_bucket" "state"', ACCOUNT))

    def test_the_pointer_holds_no_credential(self):
        pointer = block("account_pointer = {", ACCOUNT)
        keys = set(re.findall(r"^\s+(\w+)\s+=", pointer, re.M))
        self.assertEqual(keys, {"account_id", "region", "state_bucket", "terraform_role", "stage", "email"})
        stage = block("stage_pointer = local.stage_on ? {", STAGE)
        self.assertEqual(set(re.findall(r"^\s+(\w+)\s+=", stage, re.M)), {"hostname", "access_team_domain", "access_aud", "site_access_aud", "tunnel_secret_name"})
        self.assertIn("site_access_aud    = var.stage_host.site_access_aud", stage)
        self.assertRegex(VARS, r"site_access_aud\s*= optional\(string\)")
        self.assertRegex(HOST_VARS, r"site_access_aud\s*= optional\(string\)")
        self.assertIn("value = var.stage.site_access_aud", block('output "site_access_aud"', HOST_OUT))
        email = EMAIL.split("  email_pointer =", 1)[1].split("\n}", 1)[0]
        self.assertEqual(set(re.findall(r"^\s+(\w+)\s+=", email, re.M)), {"identity_arn", "from", "configuration_set_arn"})


class ProductionAccountTests(unittest.TestCase):
    def test_two_new_accounts_use_distinct_private_addresses_and_no_staging_access(self):
        for name in ("prod", "backup"):
            module = block(f'module "family_{name}_account"', PRODUCTION)
            self.assertRegex(module, rf'app\s+= "family-{name}"')
            self.assertRegex(module, rf"email\s+= try\(local\.people\.family_{name}_account, null\)")
            self.assertRegex(module, rf"aws\.app = aws\.family_{name}")
            self.assertRegex(module, r"appliers\s+= local\.family_production_appliers")
            self.assertNotRegex(module, r"\bstage\s*=")
            if name == "backup":
                self.assertNotRegex(module, r"\bemail_sender\s*=")
        self.assertIn('distinct([', block('resource "terraform_data" "family_production_addresses"', PRODUCTION))
        self.assertNotRegex(PRODUCTION, r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[a-z]{2,}")

    def test_both_bootstrap_roles_are_adopted_with_the_pinned_apply_policy(self):
        pin = block('family_production_appliers =', PRODUCTION)
        self.assertIn("aws_iam_role.jumpbox_admin[0].arn", pin)
        self.assertIn("applier_instance_arn      = local.family_admin_instances[0]", pin)
        self.assertRegex(pin, r"restrict_bootstrap\s+= true")
        self.assertRegex(pin, r'bootstrap_role_name\s+= "FamilyAccountBootstrapRole"')
        self.assertNotIn("nextjs_dev_role_arn", PRODUCTION)
        # The owner, 2026-12-05: jumpbox-2 (the same role) is the break-glass applier; no other instance.
        self.assertIn("break_glass_instance_arns = slice(local.family_admin_instances, 1, length(local.family_admin_instances))", pin)
        admins = PRODUCTION.split("family_admin_instances = concat(", 1)[1].split("\n  )\n", 1)[0]
        self.assertIn("var.enable_jumpbox ? [aws_instance.jumpbox[0].arn] : []", admins)
        self.assertIn("var.enable_jumpbox_2 ? [aws_instance.jumpbox_2[0].arn] : []", admins)
        self.assertEqual(PRODUCTION.count("aws_instance."), 2)
        imported = re.findall(r"to\s+= (module\.family_\w+_account\.aws_iam_role\.organization_access\[0\])", PRODUCTION)
        self.assertEqual(set(imported), {
            "module.family_prod_account.aws_iam_role.organization_access[0]",
            "module.family_backup_account.aws_iam_role.organization_access[0]",
        })
        bootstrap = block('resource "aws_iam_role" "organization_access"', ACCOUNT)
        self.assertIn("assume_role_policy = local.apply_trust", bootstrap)
        self.assertIn("prevent_destroy = true", bootstrap)

    def test_shared_jumpbox_role_cannot_bypass_the_pin_while_new_accounts_bootstrap(self):
        policy = block('resource "aws_iam_role_policy" "family_bootstrap_pin"', PRODUCTION)
        self.assertIn('Effect   = "Deny"', policy)
        self.assertIn('Action   = "sts:AssumeRole"', policy)
        self.assertIn('Resource = "arn:aws:iam::*:role/${local.family_production_appliers.bootstrap_role_name}"', policy)
        self.assertIn('ArnNotEqualsIfExists', policy)
        self.assertIn('"ec2:SourceInstanceARN" = concat([local.family_production_appliers.applier_instance_arn], local.family_production_appliers.break_glass_instance_arns)', policy)
        self.assertNotIn("firecracker_dev", PRODUCTION)
        self.assertNotIn("nextjs_dev", PRODUCTION)
        for scope in ("prod", "backup"):
            module = block(f'module "family_{scope}_account"', PRODUCTION)
            self.assertRegex(module, r"depends_on\s+= \[terraform_data\.family_production_addresses, aws_iam_role_policy\.family_bootstrap_pin\]")
            self.assertIn('id = local.family_production_appliers.bootstrap_role_name', PRODUCTION)

    def test_recovery_scopes_keep_rds_and_dump_access_in_their_respective_accounts(self):
        self.assertIn('family_primary_region  = "us-west-1"', PRODUCTION)
        self.assertIn('family_recovery_region = "us-west-2"', PRODUCTION)
        prod = block('module "family_prod_account"', PRODUCTION)
        backup = block('module "family_backup_account"', PRODUCTION)
        self.assertIn("concat(local.family_recovery_kms_actions, local.family_recovery_postgres_actions, local.family_recovery_instance_backup_actions)", prod)
        self.assertIn('concat(local.family_recovery_kms_actions, local.family_recovery_dump_actions, local.family_recovery_postgres_actions, ["rds:CreateDBInstance", "rds:DeleteDBInstanceAutomatedBackup", "rds:DescribeDBInstanceAutomatedBackups"])', backup)
        self.assertNotIn('"rds:CreateDBInstance"', prod)
        self.assertRegex(backup, r"\ballow_buckets\s*=\s*true\b")
        self.assertNotIn("allow_buckets", prod)
        self.assertNotRegex(PRODUCTION, r'"(?:rds|s3|kms|ec2):\*"')
        self.assertIn('"rds:StartDBInstanceAutomatedBackupsReplication"', PRODUCTION)
        self.assertIn('"rds:RestoreDBInstanceToPointInTime"', PRODUCTION)
        self.assertIn('"ec2:CreateVpc"', PRODUCTION)
        self.assertIn('"ec2:CreateSubnet"', PRODUCTION)
        self.assertIn('"ec2:AcceptVpcPeeringConnection"', PRODUCTION)
        self.assertIn('"ec2:CreateRoute"', PRODUCTION)
        for module in (prod, backup):
            self.assertRegex(module, r"peer_vpc_arn\s+= data\.aws_vpc\.selected\.arn")
        for action in ("CreateInternetGateway", "CreateVpcPeeringConnection", "RunInstances"):
            self.assertNotIn(action, PRODUCTION)
        self.assertIn('"s3:ReplicateObject"', PRODUCTION)
        self.assertNotIn('"s3:ReplicateDelete"', PRODUCTION)

    def test_family_backup_only_uses_the_named_production_and_backup_accounts(self):
        source = (ROOT / "family-production-backup.tf").read_text()
        for flag in ("family_backup_storage_enabled", "family_backup_ledger_enabled", "family_regional_rds_backup_enabled"):
            self.assertRegex(source, rf"\b{flag}\s*=\s*false\b")
        for account in ("prod", "backup"):
            provider = block(f'provider "aws" {{\n  alias  = "family_{account}_recovery"', source)
            self.assertRegex(provider, r"\bregion\s*=\s*local\.family_recovery_region\b")
            self.assertIn(f"${{module.family_{account}_account.account_id}}:role/", provider)
        settings = block('module "family_backup"', source)
        for key, alias in (
            ("aws", "family_backup"), ("aws.backup_recovery", "family_backup_recovery"),
            ("aws.prod", "family_prod"), ("aws.prod_recovery", "family_prod_recovery"),
        ):
            self.assertRegex(settings, rf"(?m)^\s*{re.escape(key)}\s*=\s*aws\.{alias}$")
        self.assertIn("depends_on", settings)
        self.assertIn("aws_organizations_policy_attachment.family_backup_ledger", settings)
        guard = block('resource "aws_organizations_policy" "family_backup_ledger"', source)
        self.assertIn('"dynamodb:CreateTableReplica"', guard)
        self.assertIn(':${module.family_backup_account.account_id}:table/${local.family_erasure_ledger_name}', guard)
        self.assertNotIn("dynamodb_replica_table", block('module "family_prod_account"', PRODUCTION))
        self.assertNotIn("dynamodb_replica_table", FAMILY)

    def test_account_bootstrap_follows_guards_and_audit(self):
        account = block('resource "aws_organizations_account" "this"', ACCOUNT)
        self.assertIn("depends_on = [aws_organizations_policy_attachment.guardrails, aws_organizations_policy_attachment.recovery]", account)
        for scope in ("prod", "backup"):
            module = block(f'module "family_{scope}_account"', PRODUCTION)
            self.assertRegex(module, r"bootstrap_audit_key_arn\s+= aws_kms_key\.security_cloudtrail\.arn")
        bootstrap = block('resource "aws_iam_role" "organization_access"', ACCOUNT)
        self.assertIn("condition     = var.bootstrap_audit_key_arn != null", bootstrap)
        apply_role = block('resource "aws_iam_role" "terraform"', ACCOUNT)
        public_access = block('resource "aws_s3_account_public_access_block" "this"', ACCOUNT)
        for resource in (apply_role, public_access):
            self.assertRegex(resource, r"depends_on\s+= \[aws_iam_role\.organization_access\]")

    def test_budget_alert_is_production_only(self):
        self.assertRegex(block('module "family_prod_account"', PRODUCTION), r'monthly_budget_usd\s+= 150')
        self.assertNotIn('monthly_budget_usd', block('module "family_backup_account"', PRODUCTION))
        self.assertIn('to   = aws_budgets_budget.monthly[0]', ACCOUNT)

    def test_audit_encryption_accepts_exact_accounts_without_config_access(self):
        key = block('resource "aws_kms_key" "security_cloudtrail"', AUDIT)
        trail = block('resource "aws_cloudtrail" "security"', AUDIT)
        for scope in ("prod", "backup"):
            account = f"module.family_{scope}_account.account_id"
            self.assertIn(account, key)
            self.assertEqual(AUDIT.count(account), 1)
        self.assertIn('Principal = { Service = "cloudtrail.amazonaws.com" }', key)
        self.assertIn('"aws:SourceArn" = local.security_trail_arn', key)
        self.assertIn('is_organization_trail         = true', trail)
        self.assertIn('kms_key_id                    = aws_kms_key.security_cloudtrail.arn', trail)
        self.assertIn('s3_bucket_name                = aws_s3_bucket.security_audit.id', trail)


class StageTests(unittest.TestCase):
    def test_access_covers_only_the_login_path_and_admits_the_family_allowlist(self):
        login = block('resource "cloudflare_zero_trust_access_application" "login"', HOST)
        self.assertIn("domain           = local.login_path", login)
        self.assertIn('destinations     = [{ type = "public", uri = local.login_path }]', login)
        self.assertIn("policies         = [for i, id in var.stage.login_policy_ids : { id = id, precedence = i + 1 }]", login)
        self.assertIn("login_policy_ids = [cloudflare_zero_trust_access_policy.cc_games_allowed.id]", FAMILY)

    def test_the_rest_of_the_host_bypasses_for_the_apis_own_token(self):
        public = block('resource "cloudflare_zero_trust_access_application" "public"', HOST)
        self.assertIn("domain       = var.stage.hostname", public)
        self.assertIn('decision   = "bypass"', block('resource "cloudflare_zero_trust_access_policy" "public"', HOST))

    def test_the_connector_requires_access_on_the_login_path_then_the_api_then_zero_cache_then_404(self):
        config = block('resource "cloudflare_zero_trust_tunnel_cloudflared_config" "stage"', HOST)
        login_rule = config[config.index("# The sign-in"):config.index("path     = var.stage.api_path_regex")]
        self.assertIn("required  = true", login_rule)
        self.assertIn("aud_tag   = [cloudflare_zero_trust_access_application.login.aud]", login_rule)
        order = [config.index(s) for s in ('path     = "^${replace(var.stage.login_path', "path     = var.stage.api_path_regex",
                                             'path     = local.sync_path_regex\n        service  = "http://localhost:${var.stage.zero_port}"',
                                             '[{ service = "http_status:404" }]')]
        self.assertEqual(order, sorted(order))
        self.assertIn('api_port         = 8081', FAMILY)
        self.assertIn('zero_port        = 4848', FAMILY)

    def test_the_login_path_is_a_plain_path(self):
        self.assertIn('can(regex("^/[A-Za-z0-9/_-]+$", var.stage.login_path))', HOST_VARS)
        self.assertRegex(family_setting("login_path"), r"^/[A-Za-z0-9/_-]+$")

    def test_familys_regexes_route_exactly_its_api_paths_and_never_zero_caches_calls(self):
        login = re.compile("^" + re.escape(family_setting("login_path")))  # what the module writes, escaped
        api = re.compile(family_setting("api_path_regex"))
        for path in ("/family/native/login", "/family/native/login?challenge=x"):
            self.assertTrue(login.search(path), path)
        for path in ("/family/v1/native/token", "/healthz", "/", "/x/family/native/login"):
            self.assertFalse(login.search(path), path)
        # The API's routes the app calls (dolphin-labs apps/family/server/src/family/http.ts, FamilySession.swift).
        for path in ("/family/v1/native/token", "/family/v1/site/token", "/family/v1/refresh", "/family/v1/sign-out", "/family/native/login", "/healthz",
                     # Family's own sign-in (Sign in with Apple, email codes, adding a way, Apple's notifications).
                     "/family/v1/native/apple", "/family/v1/native/email/start", "/family/v1/native/email/verify",
                     "/family/v1/native/methods", "/family/v1/native/methods/email/verify",
                     "/family/v1/native/apple/notifications"):
            self.assertTrue(api.search(path), path)
        # zero-cache's own calls to the API, the lobby's routes, and anything else, never reach the API from outside.
        for path in ("/family/zero/query", "/family/zero/mutate", "/zero/query", "/me", "/family", "/healthzx", "/",
                     "/sync/v49/connect", "/x/family/v1/refresh"):
            self.assertFalse(api.search(path), path)

    def test_the_hostname_appears_only_after_access_and_the_rules(self):
        dns = block('resource "cloudflare_dns_record" "stage"', HOST)
        for dep in ("cloudflare_zero_trust_access_application.login,", "cloudflare_zero_trust_access_application.public,",
                    "cloudflare_zero_trust_tunnel_cloudflared_config.stage,"):
            self.assertIn(dep, dns)
        self.assertIn("proxied = true", dns)

    def test_the_connector_token_goes_to_the_apps_account_only(self):
        secret = block('resource "aws_secretsmanager_secret" "tunnel"', STAGE)
        version = block('resource "aws_secretsmanager_secret_version" "tunnel"', STAGE)
        self.assertIn("provider                = aws.app", secret)
        self.assertIn("provider      = aws.app", version)
        # One way out of the host module, one way in here: the secret's value, under the same name and key.
        self.assertEqual(HOST.count("cloudflared_token.stage.token") + HOST_OUT.count("cloudflared_token.stage.token"), 1)
        output = block('output "tunnel_token"', HOST_OUT)
        self.assertIn("value     = data.cloudflare_zero_trust_tunnel_cloudflared_token.stage.token", output)
        self.assertIn("sensitive = true", output)
        self.assertIn("stage_tunnel_token = module.family_stage_host.tunnel_token", FAMILY)
        self.assertEqual(STAGE.count("var.stage_tunnel_token"), 1)
        self.assertIn('name                    = "${var.app}/nonprod/tunnel"', secret)
        self.assertIn("secret_string = jsonencode({ TUNNEL_TOKEN = var.stage_tunnel_token })", version)
        self.assertNotIn("token", OUT)


# The staging host's Cloudflare objects as modules/app-account declared them (less `count` and `[0]`). A moved
# object plans no change only while its arguments stay these.
HOST_BLOCKS = {
    "cloudflare_zero_trust_access_application.login": r'''
  account_id       = var.stage.cloudflare_account_id
  name             = "${var.ou_name} staging sign-in"
  type             = "self_hosted"
  domain           = local.login_path
  destinations     = [{ type = "public", uri = local.login_path }]
  session_duration = "12h"
  allowed_idps     = var.stage.idp_ids
  policies         = [for i, id in var.stage.login_policy_ids : { id = id, precedence = i + 1 }]
''',
    "cloudflare_zero_trust_access_policy.public": r'''
  account_id = var.stage.cloudflare_account_id
  name       = "${var.ou_name} staging (public; the API's own token)"
  decision   = "bypass"
  include    = [{ everyone = {} }]
''',
    "cloudflare_zero_trust_access_application.public": r'''
  account_id   = var.stage.cloudflare_account_id
  name         = "${var.ou_name} staging (public; the API's own token)"
  type         = "self_hosted"
  domain       = var.stage.hostname
  destinations = [{ type = "public", uri = var.stage.hostname }]
  policies     = [{ id = cloudflare_zero_trust_access_policy.public.id, precedence = 1 }]
''',
    "cloudflare_zero_trust_tunnel_cloudflared.stage": r'''
  account_id = var.stage.cloudflare_account_id
  name       = "${var.app}-stage"
  config_src = "cloudflare"
''',
    "cloudflare_zero_trust_tunnel_cloudflared_config.stage": r'''
  account_id = var.stage.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.stage.id
  config = {
    ingress = concat(
      [
        {
          # The sign-in: behind Access, and the connector checks the Access token too.
          hostname = var.stage.hostname
          path     = "^${replace(var.stage.login_path, ".", "\\.")}"
          service  = "http://localhost:${var.stage.api_port}"
          origin_request = {
            access = {
              required  = true
              team_name = var.stage.team_name
              aud_tag   = [cloudflare_zero_trust_access_application.login.aud]
            }
          }
        },
        {
          hostname = var.stage.hostname
          path     = var.stage.api_path_regex
          service  = "http://localhost:${var.stage.api_port}"
        },
      ],
      var.stage.zero_port == null ? [] : [{
        hostname = var.stage.hostname
        path     = local.sync_path_regex
        service  = "http://localhost:${var.stage.zero_port}"
      }],
      [{ service = "http_status:404" }],
    )
  }
''',
    "cloudflare_dns_record.stage": r'''
  zone_id = var.stage.zone_id
  name    = var.stage.hostname
  type    = "CNAME"
  content = "${cloudflare_zero_trust_tunnel_cloudflared.stage.id}.cfargotunnel.com"
  proxied = true
  ttl     = 1
  comment = "${var.app} staging (${var.app} account); ${var.stage.login_path} behind Access"
  # The URL exists only after its Access applications and the tunnel's rules do.
  depends_on = [
    cloudflare_zero_trust_access_application.login,
    cloudflare_zero_trust_access_application.public,
    cloudflare_zero_trust_tunnel_cloudflared_config.stage,
  ]
''',
    "data.cloudflare_zero_trust_tunnel_cloudflared_token.stage": r'''
  account_id = var.stage.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.stage.id
''',
}


def declared(text):
    """The addresses of the Cloudflare resources and data sources a .tf file declares."""
    return [("data." if kind == "data" else "") + f"{typ}.{name}"
            for kind, typ, name in re.findall(r'^(resource|data) "(cloudflare_\w+)" "(\w+)"', text, re.M)]


def normal(body):
    return [" ".join(line.split()) for line in body.splitlines() if line.strip()]


class StageHostMoveTests(unittest.TestCase):
    def test_every_cloudflare_object_is_in_the_host_module_with_the_same_arguments(self):
        found = [a for path in sorted(HOST_MOD.glob("*.tf")) for a in declared(path.read_text())]
        self.assertEqual(sorted(found), sorted(HOST_BLOCKS))
        for address, body in HOST_BLOCKS.items():
            parts = address.split(".")
            kind = "data" if parts[0] == "data" else "resource"
            actual = block(f'{kind} "{parts[-2]}" "{parts[-1]}"', HOST)
            self.assertEqual(normal(actual[actual.index("{") + 1:-1]), normal(body), address)
        self.assertIn('login_path = "${var.stage.hostname}${var.stage.login_path}"', HOST)
        self.assertNotIn('"aws_', "".join(path.read_text() for path in HOST_MOD.glob("*.tf")))

    def test_each_resource_is_moved_once_and_nothing_else_is(self):
        root = "".join(path.read_text() for path in sorted(ROOT.glob("*.tf")))
        moves = [(source, target) for source, target in
                 re.findall(r"^moved \{\s*from\s*=\s*(\S+)\s+to\s*=\s*(\S+)\s*\}", root, re.M)
                 if "module.family_stage_host" in source + target or re.match(r"module\.family_account\.cloudflare_", source)]
        resources = [a for a in HOST_BLOCKS if not a.startswith("data.")]
        self.assertEqual(sorted(moves), sorted((f"module.family_account.{a}[0]", f"module.family_stage_host.{a}") for a in resources))

    def test_the_names_cloudflare_has_are_built_from_the_same_values(self):
        for module in ("family_account", "family_stage_host"):
            call = block(f'module "{module}"', FAMILY)
            self.assertRegex(call, r'(?m)^\s+app\s+= "family"$')
            self.assertRegex(call, r'(?m)^\s+ou_name\s+= "Family"$')
        # The host outlives the account: its call takes nothing from the account's.
        self.assertNotIn("module.family_account", block('module "family_stage_host"', FAMILY))

    def test_the_account_module_keeps_no_cloudflare_object_for_a_stage(self):
        self.assertEqual(declared(STAGE), [])
        left = [a for path in sorted(MOD.glob("*.tf")) for a in declared(path.read_text())]
        self.assertEqual([a for a in left if not re.search(r"\.(production|sender\w*)$", a)], [])
        call = block("stage_host = {", block('module "family_account"', FAMILY))
        for key in ("hostname", "access_team_domain", "access_aud", "site_access_aud"):
            self.assertRegex(call, rf"(?m)^\s+{key}\s+= module\.family_stage_host\.{key}$")
        # A sensitive value among them would make the whole pointer sensitive, and every plan stop at the root's output of it.
        self.assertNotIn("tunnel_token", call)
        self.assertNotIn("sensitive", block('output "family_terraform"', FAMILY))
        # Terraform prints a variable's value when its own check fails, whatever it is marked as: no check on the token.
        self.assertNotIn("validation", block('variable "stage_tunnel_token"', (MOD / "variables.tf").read_text()))

    def test_the_sync_path_has_one_definition_for_both_tunnels(self):
        link = HOST_MOD / "sync-path.tf"
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), MOD / "sync-path.tf")
        definitions = [path for path in ROOT.glob("**/*.tf")
                       if not path.is_symlink() and ".terraform" not in path.parts
                       and re.search(r"(?m)^\s*sync_path_regex\s*=", path.read_text())]
        self.assertEqual(definitions, [MOD / "sync-path.tf"])
        self.assertIn("path     = local.sync_path_regex", (MOD / "production-tunnel.tf").read_text())


class EmailTests(unittest.TestCase):
    def test_the_identity_is_in_the_apps_account_with_dkim_and_its_own_mail_from(self):
        identity = block('resource "aws_sesv2_email_identity" "sender"', EMAIL)
        self.assertRegex(identity, r"provider\s+= aws\.app")
        self.assertRegex(identity, r"email_identity\s+= var\.email_sender\.domain")
        mail_from = block('resource "aws_sesv2_email_identity_mail_from_attributes" "sender"', EMAIL)
        self.assertIn("provider               = aws.app", mail_from)
        self.assertIn('local.email_on ? "bounce.${var.email_sender.domain}" : null', EMAIL)
        dkim = block('resource "cloudflare_dns_record" "sender_dkim"', EMAIL)
        self.assertIn("count   = local.email_on ? 3 : 0", dkim)
        self.assertIn("proxied = false", dkim)
        self.assertIn('content  = "feedback-smtp.${var.region}.amazonses.com"', block('resource "cloudflare_dns_record" "sender_mail_from_mx"', EMAIL))
        self.assertIn('include:amazonses.com', block('resource "cloudflare_dns_record" "sender_mail_from_spf"', EMAIL))

    def test_nothing_here_can_send_or_holds_a_credential(self):
        # Sending is granted in the app's repository, to its task role; no user, key or SMTP password here.
        code = "\n".join(line for line in EMAIL.splitlines() if not line.lstrip().startswith("#"))
        for word in ("aws_iam_user", "aws_iam_access_key", "aws_iam_role", "ses:Send", "smtp_password", "secret"):
            self.assertNotIn(word, code)

    def test_family_sends_from_its_own_subdomain_never_the_apex(self):
        sender = block("family_email_sender = {", FAMILY)
        domain = re.search(r'domain\s+= "([^"]+)"', sender).group(1)
        self.assertTrue(domain.endswith(".dolphin-labs.dev"), domain)
        # The apex is the work address's SES identity in the Dolphin account (dolphin-labs-email-send.tf).
        self.assertNotEqual(domain, "dolphin-labs.dev")
        self.assertIn("zone_id         = var.dolphin_zone_id", sender)
        self.assertRegex(sender, r'from_local_part = "[a-z0-9.+-]+"')



class ProductionIngressTests(unittest.TestCase):
    def test_family_production_connector_defaults_off_and_uses_the_reviewed_route(self):
        ingress = (ROOT / "family-production-ingress.tf").read_text()
        self.assertRegex(ingress, r"family_production_tunnel_enabled\s+= false")
        self.assertRegex(ingress, r'family_production_api_host\s+= "family-api\.dolphin-labs\.dev"')
        module = block('module "family_prod_account"', PRODUCTION)
        self.assertRegex(module, r"aws\.app\s+= aws\.family_prod")
        tunnel = block("production_tunnel = local.family_production_tunnel_enabled ? {", module)
        self.assertIn("hostname              = local.family_production_api_host", tunnel)
        self.assertRegex(tunnel, r"api_port\s+= 8081")
        self.assertRegex(tunnel, r"sync_port\s+= 4848")
        self.assertRegex(tunnel, r'api_path_regex\s+= "\^/\(family/v1/\|healthz\$\)"')
        self.assertRegex(tunnel, r'denied_path_regex\s+= "\^/family/\(native\|zero\)/"')
        self.assertNotIn("production_tunnel", block('module "family_backup_account"', PRODUCTION))


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
