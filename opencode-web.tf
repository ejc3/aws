# OpenCode 2 shared web services for nextjs-ct accounts, each behind its own exact-host Cloudflare Access application
# overriding the *.cc-games.dev wildcard (so the preview automation service token never reaches OpenCode). The owner
# keeps opencode.cc-games.dev (owner-only policy); each member account with an email in people/addresses gets
# opencode-<user>.cc-games.dev admitting only that member and the owner. Publish container setup only after every gate
# exists.
locals {
  opencode_web = {
    hostname   = "opencode.${local.nextjs_domain}"
    user       = one(local.nextjs_ct_owners)
    port       = 49374 # OpenCode 2's Linux shared-service port, loopback only inside each container
    proxy_port = 49375 # The container's authenticated Cloudflare-facing proxy
  }

  opencode_web_member_users = [
    for u in local.nextjs_ct_member_users : u if coalesce(try(local.nextjs_user_emails[u], null), "") != ""
  ]

  opencode_web_users = merge(
    {
      (local.opencode_web.user) = {
        hostname   = local.opencode_web.hostname
        port       = local.opencode_web.port
        proxy_port = local.opencode_web.proxy_port
        seed       = contains(local.nextjs_opencode_seed_users, local.opencode_web.user)
      }
    },
    {
      for u in local.opencode_web_member_users : u => {
        hostname   = "opencode-${u}.${local.nextjs_domain}"
        port       = local.opencode_web.port
        proxy_port = local.opencode_web.proxy_port
        seed       = contains(local.nextjs_opencode_seed_users, u)
      }
    },
  )

  opencode_web_route_access = merge(
    {
      (local.opencode_web.hostname) = {
        required = true, teamName = "ejc3", audTag = [cloudflare_zero_trust_access_application.opencode_web.aud]
      }
    },
    {
      for u in local.opencode_web_member_users : local.opencode_web_users[u].hostname => {
        required = true, teamName = "ejc3", audTag = [cloudflare_zero_trust_access_application.opencode_web_member[u].aud]
      }
    },
  )
}

resource "cloudflare_zero_trust_access_policy" "opencode_web_owner" {
  account_id       = var.cloudflare_account_id
  name             = "OpenCode: owner only"
  decision         = "allow"
  session_duration = "24h"
  include          = [{ email = { email = local.browser_manager_owner } }]
}

resource "cloudflare_zero_trust_access_application" "opencode_web" {
  account_id       = var.cloudflare_account_id
  name             = "OpenCode web"
  domain           = local.opencode_web.hostname
  type             = "self_hosted"
  session_duration = "24h"
  allowed_idps = concat(
    cloudflare_zero_trust_access_identity_provider.github[*].id,
    cloudflare_zero_trust_access_identity_provider.google[*].id,
    [cloudflare_zero_trust_access_identity_provider.onetimepin.id],
  )
  policies = [{ id = cloudflare_zero_trust_access_policy.opencode_web_owner.id, precedence = 1 }]
}

resource "cloudflare_zero_trust_access_policy" "opencode_web_member" {
  for_each         = toset(local.opencode_web_member_users)
  account_id       = var.cloudflare_account_id
  name             = "OpenCode (${each.key}): member and owner"
  decision         = "allow"
  session_duration = "24h"
  include = [
    for email in distinct([local.browser_manager_owner, local.nextjs_user_emails[each.key]]) : { email = { email = email } }
  ]

  lifecycle {
    precondition {
      condition     = can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", local.nextjs_user_emails[each.key]))
      error_message = "people/addresses: nextjs_user_emails[${each.key}] must be one email address."
    }
  }
}

resource "cloudflare_zero_trust_access_application" "opencode_web_member" {
  for_each         = toset(local.opencode_web_member_users)
  account_id       = var.cloudflare_account_id
  name             = "OpenCode web (${each.key})"
  domain           = local.opencode_web_users[each.key].hostname
  type             = "self_hosted"
  session_duration = "24h"
  allowed_idps = concat(
    cloudflare_zero_trust_access_identity_provider.github[*].id,
    cloudflare_zero_trust_access_identity_provider.google[*].id,
    [cloudflare_zero_trust_access_identity_provider.onetimepin.id],
  )
  policies = [{ id = cloudflare_zero_trust_access_policy.opencode_web_member[each.key].id, precedence = 1 }]
}
