# family-rehearsal-mail.tf
#
# The address of a stand-in for a mail service, for Family's rehearsal directory alone (family-identity-rehearsal.tf): dolphin-labs' Worker
# `family-rehearsal-mail`. The rehearsal hands it the mails to its made-up people over a service binding, and it keeps them for an hour. The
# program that plays those people reads them here, as people read their mail. No real address is ever mailed: the stand-in takes only
# addresses under `family-rehearsal.invalid`, which no mail can reach.
#
#   - https://family-rehearsal-mail.dolphin-labs.dev, all of it behind Access: one service token of its own, and nobody else. Neither the
#     rehearsal's own token nor our agents' is let in.
#   - Only the filling program's environment has the token (`family-identity-rehearsal`), not the deploy's.
#
# OFF. The Worker exists first (dolphin-labs' first deploy of it), then this. It goes with the rehearsal, on the same last day: this is switched
# off first, then the Worker is deleted. It needs family-identity-rehearsal.tf switched on, whose environment it writes to.
locals {
  family_rehearsal_mail = {
    enabled  = false
    worker   = "family-rehearsal-mail"
    hostname = "family-rehearsal-mail.dolphin-labs.dev"
  }
  family_rehearsal_mail_on = local.family_rehearsal_mail.enabled ? 1 : 0
}

resource "cloudflare_zero_trust_access_service_token" "family_rehearsal_mail" {
  count      = local.family_rehearsal_mail_on
  account_id = var.cloudflare_account_id
  name       = "dolphin-labs-family-rehearsal-mail"
  # 20 days: longer than it is used, and over by itself if somebody forgets it
  duration = "480h"
}

resource "cloudflare_zero_trust_access_policy" "family_rehearsal_mail" {
  count            = local.family_rehearsal_mail_on
  account_id       = var.cloudflare_account_id
  name             = "Family rehearsal mail: the filling program"
  decision         = "non_identity"
  session_duration = "1h"

  include = [{
    service_token = {
      token_id = cloudflare_zero_trust_access_service_token.family_rehearsal_mail[0].id
    }
  }]
}

resource "cloudflare_zero_trust_access_application" "family_rehearsal_mail" {
  count            = local.family_rehearsal_mail_on
  account_id       = var.cloudflare_account_id
  name             = "Family rehearsal mail (protected host)"
  type             = "self_hosted"
  domain           = local.family_rehearsal_mail.hostname
  session_duration = "1h"

  destinations = [
    { type = "public", uri = local.family_rehearsal_mail.hostname },
  ]

  # Declared here, never left out: an application with no policy attached lets every request through.
  policies = [
    { id = cloudflare_zero_trust_access_policy.family_rehearsal_mail[0].id, precedence = 1 },
  ]
}

# The Worker's own URLs, workers.dev and previews, held off. The script is dolphin-labs'.
resource "cloudflare_workers_script_subdomain" "family_rehearsal_mail" {
  count            = local.family_rehearsal_mail_on
  account_id       = var.cloudflare_account_id
  script_name      = local.family_rehearsal_mail.worker
  enabled          = false
  previews_enabled = false
}

resource "cloudflare_workers_custom_domain" "family_rehearsal_mail" {
  count      = local.family_rehearsal_mail_on
  account_id = var.cloudflare_account_id
  zone_id    = var.dolphin_zone_id
  hostname   = local.family_rehearsal_mail.hostname
  service    = local.family_rehearsal_mail.worker
  # Protected, and with no other address, before it is routed.
  depends_on = [
    cloudflare_zero_trust_access_application.family_rehearsal_mail,
    cloudflare_workers_script_subdomain.family_rehearsal_mail,
  ]
}

resource "github_actions_environment_secret" "family_rehearsal_mail_id" {
  provider        = github.dolphin_labs_ci
  count           = local.family_rehearsal_mail_on
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.family_identity_rehearsal[0].environment
  secret_name     = "FAMILY_REHEARSAL_MAIL_ACCESS_CLIENT_ID"
  plaintext_value = cloudflare_zero_trust_access_service_token.family_rehearsal_mail[0].client_id
}

resource "github_actions_environment_secret" "family_rehearsal_mail_secret" {
  provider        = github.dolphin_labs_ci
  count           = local.family_rehearsal_mail_on
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.family_identity_rehearsal[0].environment
  secret_name     = "FAMILY_REHEARSAL_MAIL_ACCESS_CLIENT_SECRET"
  plaintext_value = cloudflare_zero_trust_access_service_token.family_rehearsal_mail[0].client_secret
}

resource "github_actions_environment_variable" "family_rehearsal_mail_url" {
  provider      = github.dolphin_labs_ci
  count         = local.family_rehearsal_mail_on
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.family_identity_rehearsal[0].environment
  variable_name = "FAMILY_REHEARSAL_MAIL_URL"
  value         = "https://${local.family_rehearsal_mail.hostname}"
  depends_on = [
    cloudflare_workers_custom_domain.family_rehearsal_mail,
    github_actions_environment_secret.family_rehearsal_mail_id,
    github_actions_environment_secret.family_rehearsal_mail_secret,
  ]
}
