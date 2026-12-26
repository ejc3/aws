#!/usr/bin/env python3
"""Offline checks for modules/app-account (one member account per app, ejc3/constellation docs/APP-ACCOUNTS.md) and its
first caller, family-account.tf: as test-astryx-account.py pins Astryx. The account is never closed or replaced by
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
SYNC = (MOD / "stage-sync.tf").read_text()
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
        for text in (ACCOUNT, STAGE, VARS, OUT, FAMILY):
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
        for text in (FAMILY, ACCOUNT, STAGE):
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
        self.assertEqual(set(re.findall(r"^\s+(\w+)\s+=", stage, re.M)), {"hostname", "access_team_domain", "access_aud", "site_access_aud", "tunnel_secret_name", "sync_hostname", "sync_tunnel_secret_name"})
        self.assertIn("site_access_aud    = var.stage.site_access_aud", stage)
        self.assertRegex(VARS, r"site_access_aud\s*= optional\(string\)")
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
        # The broker's calls join only with production's broker, which is off (test-family-key-broker.py).
        self.assertRegex(prod, r"concat\(local\.family_recovery_kms_actions, local\.family_recovery_postgres_actions, local\.family_recovery_instance_backup_actions,\s+"
                               r"local\.family_key_broker_prod_on \? local\.family_key_broker_recovery_actions : \[\]\)")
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
        for flag, value in (("family_backup_storage_enabled", "true"), ("family_backup_ledger_enabled", "false"), ("family_regional_rds_backup_enabled", "false")):
            self.assertRegex(source, rf"\b{flag}\s*=\s*{value}\b")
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
        # what an apply does to the ledger's second side, its policy included, is among what the account's rule lets through there
        allowed = re.search(r"recovery_table_actions = .*? : concat\(\[\n(.*?)\n  \]", (MOD / "account.tf").read_text(), re.S)[1]
        self.assertIn('resource "aws_dynamodb_resource_policy" "ledger_copy"', (ROOT / "modules/family-backup/ledger.tf").read_text())
        for action in ("CreateTableReplica", "DescribeTable", "PutResourcePolicy", "GetResourcePolicy", "DeleteResourcePolicy"):
            self.assertIn(f'"dynamodb:{action}"', allowed)
        guard = block('resource "aws_organizations_policy" "family_backup_ledger"', source)
        self.assertIn('"dynamodb:CreateTableReplica"', guard)
        self.assertIn(':${module.family_backup_account.account_id}:table/${local.family_erasure_ledger_name}', guard)
        # Production may have one table there, the identity service's lock, and only with its broker; never the ledger.
        prod = block('module "family_prod_account"', PRODUCTION)
        self.assertEqual(re.findall(r"dynamodb_replica_table = (.*)", prod),
                         ['local.family_key_broker_prod_on ? "family-prod-key-locks" : null'])
        self.assertNotIn("family_erasure_ledger_name", prod)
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
        # the backup account's comes with its alerts, and with a recipient
        backup = block('module "family_backup_account"', PRODUCTION)
        self.assertRegex(backup, r'monthly_budget_usd\s+= var\.family_backup_alerts_enabled \? 10 \+ \(local\.family_production_restores\.copies \? 20 : 0\) : null\n')
        self.assertRegex(backup, r'budget_email\s+= local\.browser_manager_owner\n')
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
        login = block('resource "cloudflare_zero_trust_access_application" "login"', STAGE)
        self.assertIn("domain           = local.login_path", login)
        self.assertIn('destinations     = [{ type = "public", uri = local.login_path }]', login)
        self.assertIn("policies         = [for i, id in var.stage.login_policy_ids : { id = id, precedence = i + 1 }]", login)
        self.assertIn("login_policy_ids = [cloudflare_zero_trust_access_policy.cc_games_allowed.id]", FAMILY)

    def test_the_rest_of_the_host_bypasses_for_the_apis_own_token(self):
        public = block('resource "cloudflare_zero_trust_access_application" "public"', STAGE)
        self.assertIn("domain       = var.stage.hostname", public)
        self.assertIn('decision   = "bypass"', block('resource "cloudflare_zero_trust_access_policy" "public"', STAGE))

    def test_the_connector_requires_access_on_the_login_path_then_the_api_then_zero_cache_then_404(self):
        config = block('resource "cloudflare_zero_trust_tunnel_cloudflared_config" "stage"', STAGE)
        login_rule = config[config.index("# The sign-in"):config.index("path     = var.stage.api_path_regex")]
        self.assertIn("required  = true", login_rule)
        self.assertIn("aud_tag   = [cloudflare_zero_trust_access_application.login[0].aud]", login_rule)
        order = [config.index(s) for s in ('path     = "^${replace(var.stage.login_path', "path     = var.stage.api_path_regex",
                                             'path     = local.sync_path_regex\n        service  = "http://localhost:${var.stage.zero_port}"',
                                             '[{ service = "http_status:404" }]')]
        self.assertEqual(order, sorted(order))
        self.assertIn('api_port         = 8081', FAMILY)
        self.assertIn('zero_port        = 4848', FAMILY)

    def test_the_login_path_is_a_plain_path(self):
        self.assertIn('can(regex("^/[A-Za-z0-9/_-]+$", var.stage.login_path))', VARS)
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
                     "/family/v1/site/email/start", "/family/v1/site/email/verify",  # the website's own way
                     "/family/v1/native/methods", "/family/v1/native/methods/email/verify",
                     "/family/v1/native/apple/notifications"):
            self.assertTrue(api.search(path), path)
        # zero-cache's own calls to the API, the lobby's routes, and anything else, never reach the API from outside.
        for path in ("/family/zero/query", "/family/zero/mutate", "/zero/query", "/me", "/family", "/healthzx", "/",
                     "/sync/v49/connect", "/x/family/v1/refresh"):
            self.assertFalse(api.search(path), path)

    def test_the_hostname_appears_only_after_access_and_the_rules(self):
        dns = block('resource "cloudflare_dns_record" "stage"', STAGE)
        for dep in ("cloudflare_zero_trust_access_application.login,", "cloudflare_zero_trust_access_application.public,",
                    "cloudflare_zero_trust_tunnel_cloudflared_config.stage,"):
            self.assertIn(dep, dns)
        self.assertIn("proxied = true", dns)

    def test_the_connector_token_goes_to_the_apps_account_only(self):
        secret = block('resource "aws_secretsmanager_secret" "tunnel"', STAGE)
        version = block('resource "aws_secretsmanager_secret_version" "tunnel"', STAGE)
        self.assertIn("provider                = aws.app", secret)
        self.assertIn("provider      = aws.app", version)
        self.assertEqual(STAGE.count("cloudflared_token.stage[0].token"), 1)
        # zero-cache's own tunnel: its token is in the app's account alone, and the pointer names only the secret.
        self.assertEqual(SYNC.count("cloudflared_token.sync[0].token"), 1)
        self.assertEqual(SYNC.count("provider                = aws.app") + SYNC.count("provider      = aws.app"), 2)
        self.assertNotIn("api_port", SYNC)
        self.assertNotIn("token", OUT)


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

    def test_production_shares_that_sender_until_a_domain_of_its_own_is_chosen(self):
        mail = (ROOT / "family-production-email.tf").read_text()
        self.assertRegex(block('variable "family_production_sender"', mail), r"\n  default\s+= null\n")
        sender = block("family_production_sender = {", mail)
        for field in ("domain", "zone_id"):
            self.assertRegex(sender, rf"{field}\s+= try\(var\.family_production_sender\.{field}, local\.family_email_sender\.{field}\)")
        # Neither below staging's domain nor above it, and only with its own zone.
        variable = block('variable "family_production_sender"', mail)
        self.assertIn('endswith(".${try(var.family_production_sender.domain, "")}", ".${local.family_email_sender.domain}")', variable)
        self.assertIn('endswith(".${local.family_email_sender.domain}", ".${try(var.family_production_sender.domain, "")}")', variable)
        self.assertIn('endswith(".${var.family_production_sender.domain}", ".${self.name}")', block('data "cloudflare_zone" "family_production_sender"', mail))
        # Staging owns the return address's records of the shared domain, and nobody those of another one.
        self.assertRegex(sender, r"manage_mail_from_dns\s+= var\.family_production_sender != null")
        # The identity and its DMARC record are of the same domain.
        self.assertIn("merge(local.family_production_sender, {", block('module "family_prod_account"', PRODUCTION))
        module = block('module "family_production_email"', mail)
        self.assertRegex(module, r"sender_domain\s+= local\.family_production_sender\.domain")
        self.assertRegex(module, r"zone_id\s+= local\.family_production_sender\.zone_id")



class ProductionIngressTests(unittest.TestCase):
    def test_family_production_connector_is_on_and_uses_the_reviewed_route(self):
        ingress = (ROOT / "family-production-ingress.tf").read_text()
        self.assertRegex(ingress, r"family_production_tunnel_enabled\s+= true")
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
        # the sync server's own tunnel: its token goes to one secret, in the production account, and no address leads there yet
        self.assertRegex(ingress, r'family_production_sync_host\s+= "family-live\.dolphin-labs\.dev"')
        self.assertRegex(tunnel, r"sync_hostname\s+= local\.family_production_sync_host")
        sync = (MOD / "production-sync.tf").read_text()
        self.assertEqual(sync.count("cloudflared_token.production_sync[0].token"), 1)
        self.assertEqual(len(re.findall(r"provider\s+= aws\.app", sync)), 2)
        self.assertNotRegex(sync, r'resource "cloudflare_(dns_record|zero_trust_access)')
        self.assertNotIn("api_port", sync)


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
