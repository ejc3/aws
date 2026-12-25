# family-prod-identity.tf -- what Family's production key service needs before its first release (dolphin-labs#8192): the Worker
# `family-identity`, the token its releases deploy with, and later its address. dolphin-labs releases the Worker's code; this file
# holds none. The GitHub environments are family-prod-environments.tf's. README.md, "Family production's key service", has the order.
#
# TWO SWITCHES, both off. With both off, this file makes and reads nothing.
#   family_prod_identity_enabled          the Worker `family-identity`, empty: no code, settings, bindings or routes, workers.dev and
#                                         previews off. A deploy token for that one Worker. Both, with the account id, go to
#                                         dolphin-labs' environments. And the empty secret for the spare key that signs copies.
#   family_prod_identity_address_enabled  its address, https://family-identity.<domain>. Apply it only after the first release has
#                                         deployed code. All of the host is behind the Access sign-in but the two documents AWS reads:
#                                         /aws-federation/.well-known/jwks.json and /aws-federation/.well-known/openid-configuration.
#
# The signing key is made by scripts/family-identity-prod-key.sh, and the app-token and copies keys by
# scripts/family-identity-prod-secrets.sh, never by Terraform.
# Written for the account this repository's Cloudflare providers mint in (ejc3/aws#1687 for another).

variable "family_prod_identity_enabled" {
  type        = bool
  default     = false
  description = "Make Family production's identity Worker, empty, and its deploy token."
}

variable "family_prod_identity_address_enabled" {
  type        = bool
  default     = false
  description = "Give the identity Worker its address. Needs family_prod_identity_enabled and a first release."
  validation {
    condition     = !var.family_prod_identity_address_enabled || var.family_prod_identity_enabled
    error_message = "Turn on family_prod_identity_enabled first: an address needs its Worker."
  }
}

variable "family_prod_identity_account_id" {
  type        = string
  default     = null
  description = "The Cloudflare account of Family production's identity Worker. Needed with family_prod_identity_enabled."
  validation {
    condition     = !var.family_prod_identity_enabled || can(regex("^[0-9a-f]{32}$", var.family_prod_identity_account_id))
    error_message = "Set family_prod_identity_account_id: the Cloudflare account id, 32 hex digits."
  }
  # The deploy token is made here, with this repository's token minter. For another account it has to be made by that
  # account's own stack (ejc3/aws#1687), and this file changed to take the finished token from Secrets Manager.
  validation {
    condition     = !var.family_prod_identity_enabled || var.family_prod_identity_account_id == var.cloudflare_account_id
    error_message = "family-prod-identity.tf is written for the account of var.cloudflare_account_id. Another account needs the token made in its own stack first (ejc3/aws#1687)."
  }
}

variable "family_prod_identity_zone_id" {
  type        = string
  default     = null
  description = "The Cloudflare zone of the identity service's address. Needed with family_prod_identity_enabled."
  validation {
    condition     = !var.family_prod_identity_enabled || can(regex("^[0-9a-f]{32}$", var.family_prod_identity_zone_id))
    error_message = "Set family_prod_identity_zone_id: the Cloudflare zone id, 32 hex digits."
  }
}

variable "family_prod_identity_domain" {
  type        = string
  default     = null
  description = "That zone's domain. The address is family-identity.<domain>. Needed with family_prod_identity_enabled."
  validation {
    condition     = !var.family_prod_identity_enabled || can(regex("^[a-z0-9-]+(\\.[a-z0-9-]+)+$", var.family_prod_identity_domain))
    error_message = "Set family_prod_identity_domain: the zone's domain alone, with no scheme or path."
  }
}

# The group's id is not known here, so it has no default: look it up and give it. The plan checks its name (the token below).
variable "family_prod_identity_editor_permission_group_id" {
  type        = string
  default     = null
  description = "The id of Cloudflare's permission group to edit one Worker (GET /accounts/<id>/tokens/permission_groups). Needed with family_prod_identity_enabled."
  validation {
    condition     = !var.family_prod_identity_enabled || can(regex("^[0-9a-f]{32}$", var.family_prod_identity_editor_permission_group_id))
    error_message = "Set family_prod_identity_editor_permission_group_id: the id of the permission group to edit one Worker, 32 hex digits."
  }
}

variable "family_prod_identity_access_policy_ids" {
  type        = list(string)
  default     = null
  description = "The Access policies that say who passes the sign-in at the identity service's address, in order. Needed with family_prod_identity_address_enabled."
  validation {
    condition     = !var.family_prod_identity_address_enabled || try(length(var.family_prod_identity_access_policy_ids) > 0 && alltrue([for id in var.family_prod_identity_access_policy_ids : length(trimspace(id)) > 0]), false)
    error_message = "Set family_prod_identity_access_policy_ids: at least one Access policy id, and none empty."
  }
}

variable "family_prod_identity_workers_subdomain" {
  type        = string
  default     = null
  description = "The account's workers.dev subdomain, which the look job reads. Needed with family_prod_identity_enabled."
  validation {
    condition     = !var.family_prod_identity_enabled || can(regex("^[a-z0-9-]+$", var.family_prod_identity_workers_subdomain))
    error_message = "Set family_prod_identity_workers_subdomain: the name before .workers.dev."
  }
}

locals {
  family_prod_identity_worker = "family-identity"
  # When the deploy token ends. Renew it before: move this a year on and apply with the -replace below.
  family_prod_identity_deploy_expires = "2027-12-31T00:00:00Z"
  # The two environments of family-prod-environments.tf: the one that deploys and the one that looks.
  family_prod_identity_deploy_environment = "family-identity-prod"
  family_prod_identity_look_environment   = "family-identity-prod-look"
  family_prod_identity_environments       = toset([local.family_prod_identity_deploy_environment, local.family_prod_identity_look_environment])

  family_prod_identity_on      = var.family_prod_identity_enabled ? 1 : 0
  family_prod_identity_address = var.family_prod_identity_address_enabled ? 1 : 0
  # The environments that get what belongs to the address: none while it is off.
  family_prod_identity_address_environments = var.family_prod_identity_address_enabled ? local.family_prod_identity_environments : toset([])

  family_prod_identity_hostname = try("family-identity.${var.family_prod_identity_domain}", null)
  family_prod_identity_public_paths = [
    "aws-federation/.well-known/jwks.json",
    "aws-federation/.well-known/openid-configuration",
  ]

  family_prod_identity_editor_group_names = [
    for g in try(data.cloudflare_account_api_token_permission_groups_list.family_prod_identity[0].result, []) : g.name
    if g.id == var.family_prod_identity_editor_permission_group_id
  ]
}

# ============================================================ the Worker and its deploy token

# Empty. A release sets the code and its settings; Terraform leaves them as the release has them. workers.dev and previews are off
# from the start, and cloudflare_workers_script_subdomain below holds them off once there is code.
resource "cloudflare_worker" "family_prod_identity" {
  count      = local.family_prod_identity_on
  account_id = var.family_prod_identity_account_id
  name       = local.family_prod_identity_worker
  subdomain = {
    enabled          = false
    previews_enabled = false
  }

  # Deleting the Worker deletes its Durable Objects: every account, household and key in them. That is possible only before the
  # service's stage `keys`. From then on it is never deleted; a release shuts it.
  lifecycle {
    prevent_destroy = true
    ignore_changes  = [logpush, observability, subdomain, tags, tail_consumers]
  }
}

# The names of the account's permission groups, to check the id given.
data "cloudflare_account_api_token_permission_groups_list" "family_prod_identity" {
  count      = local.family_prod_identity_on
  provider   = cloudflare.token_minter
  account_id = var.family_prod_identity_account_id
}

# What a release deploys with: one permission, on this one Worker, by its immutable id. Rotate with
# terraform apply -replace='cloudflare_account_token.family_prod_identity_deploy[0]'
resource "cloudflare_account_token" "family_prod_identity_deploy" {
  count      = local.family_prod_identity_on
  provider   = cloudflare.token_minter
  account_id = var.family_prod_identity_account_id
  name       = "family-identity-prod-deploy"
  expires_on = local.family_prod_identity_deploy_expires
  policies = [{
    effect            = "allow"
    permission_groups = [{ id = var.family_prod_identity_editor_permission_group_id }]
    resources = jsonencode({
      "com.cloudflare.api.account.${var.family_prod_identity_account_id}" = {
        "com.cloudflare.edge.worker.script.${cloudflare_worker.family_prod_identity[0].id}" = "*"
      }
    })
  }]

  lifecycle {
    # The id is not written here: it is given, and its name must be that of a group for individual Workers that writes or edits.
    precondition {
      condition = length(local.family_prod_identity_editor_group_names) == 1 && alltrue([
        for name in local.family_prod_identity_editor_group_names :
        can(regex("^Individual Workers .*(Write|Editor|Edit)$", name)) && !strcontains(lower(name), "read")
      ])
      error_message = "family_prod_identity_editor_permission_group_id must be the id of one permission group named \"Individual Workers ...\" that ends in Write, Editor or Edit. Its name now: ${jsonencode(local.family_prod_identity_editor_group_names)}."
    }
  }
}

# Warns on every plan in the token's last 60 days.
check "family_prod_identity_deploy_token_age" {
  assert {
    condition     = !var.family_prod_identity_enabled || timecmp(plantimestamp(), timeadd(local.family_prod_identity_deploy_expires, "-1440h")) < 0
    error_message = "The deploy token of Family production's identity Worker ends on ${local.family_prod_identity_deploy_expires}. Renew it (family-prod-identity.tf)."
  }
}

# For scripts/family-identity-prod-key.sh, which reads it on the jumpbox, so that nobody sees or types it.
output "family_prod_identity_deploy_token" {
  value     = one(cloudflare_account_token.family_prod_identity_deploy[*].value)
  sensitive = true
}

output "family_prod_identity_account_id" {
  value = var.family_prod_identity_enabled ? var.family_prod_identity_account_id : null
}

resource "github_actions_environment_secret" "family_prod_identity_deploy_token" {
  count           = local.family_prod_identity_on
  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.family_prod[local.family_prod_identity_deploy_environment].environment
  secret_name     = "FAMILY_IDENTITY_PROD_DEPLOY_TOKEN"
  plaintext_value = cloudflare_account_token.family_prod_identity_deploy[0].value
  # after the environment's branch rule
  depends_on = [github_repository_environment_deployment_policy.family_prod_main]
}

resource "github_actions_environment_variable" "family_prod_identity_account_id" {
  for_each      = var.family_prod_identity_enabled ? local.family_prod_identity_environments : toset([])
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.family_prod[each.value].environment
  variable_name = "FAMILY_IDENTITY_PROD_ACCOUNT_ID"
  value         = var.family_prod_identity_account_id
  depends_on    = [github_repository_environment_deployment_policy.family_prod_main]
}

resource "github_actions_environment_variable" "family_prod_identity_workers_subdomain" {
  count         = local.family_prod_identity_on
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.family_prod[local.family_prod_identity_look_environment].environment
  variable_name = "FAMILY_IDENTITY_PROD_WORKERS_SUBDOMAIN"
  value         = var.family_prod_identity_workers_subdomain
  depends_on    = [github_repository_environment_deployment_policy.family_prod_main]
}

# ============================================================ the spare key that signs copies

# Empty here. scripts/family-identity-prod-secrets.sh puts the value: a key that goes into the Worker only after a restore.
resource "aws_secretsmanager_secret" "family_prod_identity_spare_keys" {
  count       = local.family_prod_identity_on
  name        = "family-production/identity-spare-keys"
  description = "Spare copies-signing key of Family production's identity service, used only after a restore. Written by scripts/family-identity-prod-secrets.sh."

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_secretsmanager_secret_policy" "family_prod_identity_spare_keys" {
  count               = local.family_prod_identity_on
  secret_arn          = aws_secretsmanager_secret.family_prod_identity_spare_keys[0].arn
  block_public_policy = true
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationReads"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue"]
      Resource  = aws_secretsmanager_secret.family_prod_identity_spare_keys[0].arn
      Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }
    }]
  })
}

# ============================================================ the address

# One service token for each environment, under the environment's name. Each lasts a year. Rotate one with
# terraform apply -replace='cloudflare_zero_trust_access_service_token.family_prod_identity["<environment>"]'
resource "cloudflare_zero_trust_access_service_token" "family_prod_identity" {
  for_each   = local.family_prod_identity_address_environments
  account_id = var.family_prod_identity_account_id
  name       = each.value
  duration   = "8760h"
}

resource "cloudflare_zero_trust_access_policy" "family_prod_identity_token" {
  for_each         = local.family_prod_identity_address_environments
  account_id       = var.family_prod_identity_account_id
  name             = "Family production identity: ${each.value}"
  decision         = "non_identity"
  session_duration = "24h"

  include = [{
    service_token = {
      token_id = cloudflare_zero_trust_access_service_token.family_prod_identity[each.value].id
    }
  }]
}

data "cloudflare_zero_trust_access_policy" "family_prod_identity_given" {
  for_each   = var.family_prod_identity_address_enabled ? toset(var.family_prod_identity_access_policy_ids) : toset([])
  account_id = var.family_prod_identity_account_id
  policy_id  = each.value
}

# The whole host behind the sign-in: the policies given, then the two environments' tokens.
resource "cloudflare_zero_trust_access_application" "family_prod_identity_host" {
  count            = local.family_prod_identity_address
  account_id       = var.family_prod_identity_account_id
  name             = "Family production identity (protected host)"
  type             = "self_hosted"
  domain           = local.family_prod_identity_hostname
  session_duration = "24h"
  destinations     = [{ type = "public", uri = local.family_prod_identity_hostname }]

  policies = [
    for i, id in concat(
      var.family_prod_identity_access_policy_ids,
      [for environment in local.family_prod_identity_environments : cloudflare_zero_trust_access_policy.family_prod_identity_token[environment].id],
    ) : { id = id, precedence = i + 1 }
  ]

  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = alltrue([for given in data.cloudflare_zero_trust_access_policy.family_prod_identity_given : contains(["allow", "non_identity"], given.decision)])
      error_message = "A policy of family_prod_identity_access_policy_ids must admit people or a token (allow, non_identity). A bypass policy would open the whole host."
    }
  }
}

# The Worker's own URLs, workers.dev and previews, held off. It needs the code of a first release.
resource "cloudflare_workers_script_subdomain" "family_prod_identity" {
  count            = local.family_prod_identity_address
  account_id       = var.family_prod_identity_account_id
  script_name      = cloudflare_worker.family_prod_identity[0].name
  enabled          = false
  previews_enabled = false
}

resource "cloudflare_workers_custom_domain" "family_prod_identity" {
  count      = local.family_prod_identity_address
  account_id = var.family_prod_identity_account_id
  zone_id    = var.family_prod_identity_zone_id
  hostname   = local.family_prod_identity_hostname
  service    = cloudflare_worker.family_prod_identity[0].name
  # The sign-in is there, and the other URLs are off, before the name leads to the Worker.
  depends_on = [
    cloudflare_zero_trust_access_application.family_prod_identity_host,
    cloudflare_workers_script_subdomain.family_prod_identity,
  ]

  lifecycle {
    prevent_destroy = true
  }
}

resource "cloudflare_zero_trust_access_policy" "family_prod_identity_federation" {
  count      = local.family_prod_identity_address
  account_id = var.family_prod_identity_account_id
  name       = "Family production identity: AWS federation documents (public)"
  decision   = "bypass"

  include = [{
    everyone = {}
  }]
}

# The two documents with no sign-in. AWS reads them to verify the service's tokens.
resource "cloudflare_zero_trust_access_application" "family_prod_identity_federation" {
  count        = local.family_prod_identity_address
  account_id   = var.family_prod_identity_account_id
  name         = "Family production identity: AWS federation documents (public)"
  type         = "self_hosted"
  domain       = "${local.family_prod_identity_hostname}/${local.family_prod_identity_public_paths[0]}"
  destinations = [for path in local.family_prod_identity_public_paths : { type = "public", uri = "${local.family_prod_identity_hostname}/${path}" }]
  policies     = [{ id = cloudflare_zero_trust_access_policy.family_prod_identity_federation[0].id, precedence = 1 }]
  # The rest of the host is behind the sign-in, and routed, before any of it is not.
  depends_on = [cloudflare_workers_custom_domain.family_prod_identity]
}

resource "github_actions_environment_secret" "family_prod_identity_access_client_id" {
  for_each        = local.family_prod_identity_address_environments
  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.family_prod[each.value].environment
  secret_name     = "FAMILY_IDENTITY_PROD_ACCESS_CLIENT_ID"
  plaintext_value = cloudflare_zero_trust_access_service_token.family_prod_identity[each.value].client_id
  depends_on      = [github_repository_environment_deployment_policy.family_prod_main]
}

resource "github_actions_environment_secret" "family_prod_identity_access_client_secret" {
  for_each        = local.family_prod_identity_address_environments
  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.family_prod[each.value].environment
  secret_name     = "FAMILY_IDENTITY_PROD_ACCESS_CLIENT_SECRET"
  plaintext_value = cloudflare_zero_trust_access_service_token.family_prod_identity[each.value].client_secret
  depends_on      = [github_repository_environment_deployment_policy.family_prod_main]
}

# The last thing made: it tells the release and look jobs that the address is there.
resource "github_actions_environment_variable" "family_prod_identity_routed" {
  for_each      = local.family_prod_identity_address_environments
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.family_prod[each.value].environment
  variable_name = "FAMILY_IDENTITY_PROD_ROUTED"
  value         = "yes"
  depends_on = [
    cloudflare_workers_custom_domain.family_prod_identity,
    cloudflare_zero_trust_access_application.family_prod_identity_federation,
    github_actions_environment_secret.family_prod_identity_access_client_id,
    github_actions_environment_secret.family_prod_identity_access_client_secret,
  ]
}
