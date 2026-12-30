# people.tf: where people's email addresses live, so they are not in git.
#
# Some configuration is a person's address and nothing else: who the Cloudflare Access policies let through to the dev sites, who
# owns the browser manager, the root address of the staging AWS account. They used to be literals in tracked files. They are one
# Secrets Manager secret instead, `people/addresses` in us-west-1, which this file creates as an empty container and the
# administration set fills out of band, as with every other secret here (JSON on stdin, never a file in a repo):
#
#   read -rs T; printf %s "$T" | aws secretsmanager put-secret-value --region us-west-1 \
#     --secret-id people/addresses --secret-string file:///dev/stdin; unset T
#   {"owner": "...", "family": ["...", "..."], "staging_account": "...", "colton_games_site_admins": {"prod": [...], "nonprod": [...]},
#    "dolphin_films": {"prod": {"seeds": [...], "admins": [...]}, "nonprod": {"seeds": [...], "admins": [...]}},
#    "claude_master_dashboard": ["...", "..."], "dolphin_account": "...", "constellation_account": "...", "fcvm_fleet_account": "...",
#    "astryx_account": "...", "family_account": "...", "family_prod_account": "...", "family_backup_account": "...",
#    "dolphin_steve": "..."}
#   (dolphin_account, constellation_account, fcvm_fleet_account, astryx_account and family_account are the root addresses of
#   the Dolphin, constellation, fcvm-fleet, astryx and Family member accounts, dolphin-account.tf, constellation-account.tf,
#   fcvm-fleet-account.tf, astryx-account.tf and family-account.tf. family_prod_account and family_backup_account are
#   separate root addresses validated in family-production-accounts.tf. dolphin_steve is optional: Steve's
#   address, which creates his Identity Center user and read-only assignment, dolphin-identity-center.tf. dolphin_films is
#   read by no Terraform: an administrator loads its lists into the Worker dolphin-films-prod as FILMS_SEED_EMAILS and
#   FILMS_ADMIN_EMAILS. claude_master_dashboard is optional: the people besides the
#   owner whom the claw-master dashboard admits, both its Access policy and the Worker's KV allowlist, claw-master-dashboard-site.tf. dolphin_privacy_forward is optional: where
#   Dolphin Maps's privacy alias forwards, dolphin-labs-email.tf. family_restore_codes is optional: a mailbox
#   that is opened on the owner's own phone alone, family-owner-sign-in.tf. vex_watch is optional: the people besides the owner whom the
#   VEX Watch site admits, its Access policy and the Worker's KV allowlist, vex-watch-site.tf. nextjs_user_emails is
#   optional: map of nextjs-ct Unix account name -> email address for per-account Cloudflare Access policies such as
#   OpenCode web, opencode-web.tf; ejc3 and skevh default from owner and dolphin_steve when omitted.)
#
# Terraform reads it into locals (local.people, and the names the configuration already used) wherever an address is needed.
# Every machine that plans (both jumpboxes, the Stop hook) has the administration role and can read it; a dev box cannot plan
# and the resource policy denies it the value. The value is in Terraform state like the other secrets Terraform reads. Never
# write an address into a file, a comment, a test, a commit message or a pull request: use an example.com one.
resource "aws_secretsmanager_secret" "people" {
  name                    = "people/addresses"
  description             = "People's email addresses used by configuration (JSON: owner, family, staging_account). Value set out of band; see people.tf."
  recovery_window_in_days = 7
  tags                    = { Name = "people/addresses", Project = "dev" }
}

# Administration only, whatever an identity policy elsewhere says.
resource "aws_secretsmanager_secret_policy" "people" {
  secret_arn = aws_secretsmanager_secret.people.arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = "secretsmanager:GetSecretValue"
      Resource  = aws_secretsmanager_secret.people.arn
      Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }
    }]
  })
}

data "aws_secretsmanager_secret_version" "people" {
  secret_id = aws_secretsmanager_secret.people.id
}

locals {
  people = jsondecode(data.aws_secretsmanager_secret_version.people.secret_string)

  # The names the configuration used before the addresses left git (variables or locals), so call sites change only their prefix.
  #
  # nonsensitive() on purpose. These were plain literals, and the secret's value arrives marked sensitive; consumers then plan an
  # in-place "update" for the mark alone, and the dev-staging account's update makes every value that depends on its id unknown
  # (one such plan wanted to replace the security modules' IAM roles). Unmarked, an unchanged address plans no change at all.
  # The cost: if an address DOES change, the plan prints it. Plans stay on the jumpbox and in the Stop hook's log.
  dev_allowed_emails          = nonsensitive(local.people.family)                # Cloudflare Access: who may reach every *.cc-games.dev host
  browser_manager_owner       = nonsensitive(local.people.owner)                 # the browser manager's single owner
  dev_staging_email           = nonsensitive(local.people.staging_account)       # root email of the dev-staging member account
  dolphin_account_email       = nonsensitive(local.people.dolphin_account)       # root email of the Dolphin member account
  constellation_account_email = nonsensitive(local.people.constellation_account) # root email of the constellation member account
  fcvm_fleet_account_email    = nonsensitive(local.people.fcvm_fleet_account)    # root email of the fcvm-fleet member account
  astryx_account_email        = nonsensitive(local.people.astryx_account)        # root email of the astryx member account
  family_account_email        = nonsensitive(local.people.family_account)        # root email of the Family member account
  nextjs_user_emails = merge(
    coalesce(try(nonsensitive(tostring(local.people.dolphin_steve)), null), "") != "" ? { skevh = nonsensitive(tostring(local.people.dolphin_steve)) } : {},
    try(nonsensitive(tomap(local.people.nextjs_user_emails)), null) != null ? {
      for k, v in nonsensitive(tomap(local.people.nextjs_user_emails)) : k => tostring(v)
      if v != null && tostring(v) != ""
    } : {},
    { ejc3 = local.browser_manager_owner },
  )
}

# Fail the plan, naming the key and never the value, if the secret is missing, empty, or still lacks a key. An empty Access
# allowlist or a blank account email must not reach an apply.
resource "terraform_data" "people_shape" {
  input = sha256(data.aws_secretsmanager_secret_version.people.secret_string)

  lifecycle {
    precondition {
      condition     = can(local.people.owner) && can(local.people.family) && can(local.people.staging_account) && can(local.people.dolphin_account) && can(local.people.constellation_account) && can(local.people.fcvm_fleet_account) && can(local.people.astryx_account) && can(local.people.family_account) && can(local.people.colton_games_site_admins.prod) && can(local.people.colton_games_site_admins.nonprod)
      error_message = "The people/addresses secret must be JSON with the keys owner, family, staging_account, dolphin_account, constellation_account, fcvm_fleet_account, astryx_account, family_account and colton_games_site_admins {prod, nonprod} (see people.tf)."
    }
    precondition {
      condition     = can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", local.people.owner)) && can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", local.people.staging_account)) && can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", local.people.dolphin_account)) && can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", local.people.constellation_account)) && can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", local.people.fcvm_fleet_account)) && can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", local.people.astryx_account)) && can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", local.people.family_account))
      error_message = "people/addresses: owner, staging_account, dolphin_account, constellation_account, fcvm_fleet_account, astryx_account and family_account must each be one email address."
    }
    precondition {
      condition     = length(local.people.family) > 0 && alltrue([for e in local.people.family : can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", e))])
      error_message = "people/addresses: family must be a non-empty list of email addresses (it is the Cloudflare Access allowlist)."
    }
  }
}
