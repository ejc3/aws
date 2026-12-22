# family-connect.tf
#
# The production host of Family's connection Worker (dolphin-labs-hq/dolphin-labs docs/family/CALENDARS.md, sections 7 and
# 12): the one place Google sends a person back to after they agree to connect a calendar, and the one it notifies when a
# calendar changes.
#
#   https://family-connect.dolphin-labs.dev/google/callback       <- the person's browser, sent back by Google
#   https://family-connect.dolphin-labs.dev/google/notifications  <- Google's servers: "something changed", with no content
#   https://family-connect.dolphin-labs.dev/robots.txt            <- Google's notifier, which obeys it
#
# Those three paths skip Access: neither Google's servers nor a person's browser there has a session. The Worker does its
# own checks. A return needs the random state it made, and obtains nothing until the person finishes signed in to Family. A
# notification needs the random token of a watch that the Worker started, and carries no content. Everything else on the host
# stays behind Access. Access also matches what is under a path, so the Worker itself serves these exact paths alone.
#
# ONE SWITCH, false: the Worker does not exist yet, and real calendars wait for Family's encryption. Turn it on once the
# Worker is deployed in production and its refusals are checked. Off again, it removes the public paths first, then the
# hostname. Staging does not use this host: it talks to a pretend Google.

locals {
  family_connect_routed   = false
  family_connect_worker   = "family-connect"
  family_connect_hostname = "family-connect.dolphin-labs.dev"
  family_connect_public   = ["google/callback", "google/notifications", "robots.txt"]
}

# The whole host first, so that it never answers without Access in front of it.
resource "cloudflare_zero_trust_access_application" "family_connect_host" {
  count            = local.family_connect_routed ? 1 : 0
  account_id       = var.cloudflare_account_id
  name             = "Family connections (protected host)"
  type             = "self_hosted"
  domain           = local.family_connect_hostname
  session_duration = "24h"

  destinations = [
    { type = "public", uri = local.family_connect_hostname },
  ]

  # Declared here, never left out: an application with no policy attached lets every request through.
  policies = [
    {
      id         = cloudflare_zero_trust_access_policy.cc_games_allowed.id
      precedence = 1
    },
  ]
}

resource "cloudflare_workers_custom_domain" "family_connect" {
  count      = local.family_connect_routed ? 1 : 0
  account_id = var.cloudflare_account_id
  zone_id    = var.dolphin_zone_id
  hostname   = local.family_connect_hostname
  service    = local.family_connect_worker
  depends_on = [cloudflare_zero_trust_access_application.family_connect_host]
}

resource "cloudflare_zero_trust_access_policy" "family_connect_public" {
  count      = local.family_connect_routed ? 1 : 0
  account_id = var.cloudflare_account_id
  name       = "Family connections (Google's return and notifications)"
  decision   = "bypass"

  include = [{
    everyone = {}
  }]
}

resource "cloudflare_zero_trust_access_application" "family_connect_public" {
  count      = local.family_connect_routed ? 1 : 0
  account_id = var.cloudflare_account_id
  name       = "Family connections (Google's return and notifications)"
  type       = "self_hosted"
  domain     = "${local.family_connect_hostname}/${local.family_connect_public[0]}"

  destinations = [
    for path in local.family_connect_public : { type = "public", uri = "${local.family_connect_hostname}/${path}" }
  ]

  policies = [
    {
      id         = cloudflare_zero_trust_access_policy.family_connect_public[0].id
      precedence = 1
    },
  ]

  depends_on = [cloudflare_workers_custom_domain.family_connect]
}

output "family_connect" {
  description = "Family's connection Worker in production: the addresses Google is given, null until family_connect_routed"
  value = local.family_connect_routed ? {
    callback      = "https://${local.family_connect_hostname}/google/callback"
    notifications = "https://${local.family_connect_hostname}/google/notifications"
  } : null
}
