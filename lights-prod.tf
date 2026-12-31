# lights-prod.tf
#
# The Lights site in PRODUCTION (ejc3/constellation docs/LIGHTS.md, "Production"): https://lights.dolphin-labs.dev,
# served by the Worker lights-prod (apps/lights-web/wrangler.jsonc env.production), which constellation's
# deploy-lights-web deploys from main after staging's live walk passes. The site may exist before the launch; the app
# points at it only once the owner sets "live" in constellation's config/lights-launch.json.
#
# Why this host: dolphin-labs.dev is already this account's zone (dolphin-labs-zone.tf), the app's publisher is Dolphin
# Labs (App Store Connect: "Dolphin Labs Lights", dev.dolphinlabs.lights), and the zone already carries Lights' receipts
# address (lights-receipts.tf) and Family's public pages (family-stage-public.tf). No registration, no new zone.
#
# This file is the envelope, as workers-stage.tf is staging's; Wrangler owns the code, the bindings and the versions:
#   buckets    lights-gear-photos-prod, lights-receipts-prod, lights-own-shows-prod (a house's own sequences) and
#              lights-backups-prod (the nightly backup, deleted at 31 days as staging's, lights-backups.tf): what people
#              make, production's own, private, never destroyed by a plan. The hub's releases and the songs are published
#              files, bound from the same buckets as staging (constellation-lights-hub-releases.tf,
#              constellation-lights-songs.tf). Every bucket production's wrangler.jsonc binds exists before
#              LIGHTS_PROD_ENABLED is set, or its deploy would fail.
#   secrets    workers-prod/lights/terraform: the session key (production's own, never staging's), the Access team and the
#              host application's audience, the app's bundle id for Sign in with Apple, and the photo reader's Bedrock key
#              (an IAM user of its own, lights-vision-worker-prod). scripts/workers-prod-secrets.sh lights loads it with
#              the stock's Browserbase pair from browserbase/credentials, after a deploy.
#   domain     lights.dolphin-labs.dev -> lights-prod, a Workers custom domain: a proxied record over IPv4 and IPv6. The
#              Worker has no other address (workers.dev and previews off, adopted here).
#   Access     the host's own application (the family allowlist, the agents' token and production's smoke token), more
#              specific than the *.dolphin-labs.dev previews application, which is unchanged; and one path application,
#              a bypass, for the paths the Worker gates itself: /api/v1/* (the phone's session token, and Sign in with
#              Apple's identity token), /privacy and /support (App Store Connect's URLs: self-contained pages), and /v/*
#              (the visitor page, a 404 unless a house's owner turned its secret link on).
#   smoke      production's own Access service token, and LIGHTS_PROD_URL, in constellation's main-only cloudflare-deploy
#              environment: every deploy then walks production as it walks staging (apps/lights-web/scripts/stage-smoke.mjs
#              with SMOKE_SITE=production), reading /privacy and /support with no token, as App Review does.
#
# Photos of your gear and a house's own sequences have their archives and key in lights-prod-archives.tf.
#
# Off in production until its own production key exists (its own pull request, as on staging): parcel tracking, whose key
# goes to one site at a time (scripts/lights-tracking-site.txt). The Worker says so on /api/health. Receipts by email
# waits on lights-receipts-prod.tf's second switch.
#
# ORDER. The custom domain needs the Worker, and nothing may skip Access before the Worker can verify Access's own token
# (lights-signin.tf's ORDER, for the same reason):
#   1. Merge with lights_prod_domain = false and lights_prod_bypass = false, and apply: the buckets, the Bedrock user, the
#      token key, the smoke token, the secrets container, and last the variable LIGHTS_PROD_ENABLED = "true" in
#      constellation's cloudflare-deploy environment (the environment deploy-lights-web's job runs in). Nothing answers
#      on the host: it has no record of its own, so the previews wildcard (GitHub login) still covers it. Until the
#      variable is set, constellation's deploy skips production with a warning; from the next deploy after it, the
#      deploy makes lights-prod with no address. Step 2 waits for that deploy: the custom domain needs the Worker.
#   2. lights_prod_domain = true, apply: the Worker's URL switches adopted off, the custom domain, then the host's Access
#      application; ACCESS_AUD joins the container. Then scripts/workers-prod-secrets.sh lights, and check
#      https://lights.dolphin-labs.dev/api/health (with the agents' token) says accessCheck: verified, phoneSignIn: on and
#      appleSignIn: on.
#   3. lights_prod_bypass = true, apply: the path application, and LIGHTS_PROD_URL for the smoke. The next deploy walks
#      production; until then it says production has no address yet.
#
# The public launch is the owner's call, in two places: constellation's config/lights-launch.json points the app at
# production, and lights_prod_public here opens the host's web page and /native/login's email sign-in to anyone with an
# email code. Until then they admit the family allowlist only. The phone's Sign in with Apple and the store's pages need
# neither switch: they are on the bypassed paths, which App Review must reach before the launch.
#
#   Rotate the session key (signs everyone out): terraform apply -replace='random_bytes.lights_prod_token_key', then
#   scripts/workers-prod-secrets.sh lights, after a deploy has finished. The Bedrock key the same way
#   (aws_iam_access_key.lights_vision_worker_prod).
#
# Spend: the photo reader as staging's (lights-vision.tf, about $0.001 a photo); the stock's hosted browser doubles with a
# second site reading the same pages (docs/LIGHTS.md, "Inventory": about 11 browser hours and 1.2 GB of proxy a month
# each); R2 and the Worker are within the account's plan.

locals {
  lights_prod_hostname = "lights.dolphin-labs.dev"
  lights_prod_worker   = "lights-prod"
  # The iPhone app's bundle id (App Store Connect: Dolphin Labs Lights): the audience Sign in with Apple's identity
  # tokens name. Not a secret; in each Worker's container so the Worker has one place to read it from.
  lights_bundle_id = "dev.dolphinlabs.lights"

  # The ORDER's switches, above.
  lights_prod_domain = true
  lights_prod_bypass = true
  # The public launch: the owner's call.
  lights_prod_public = false

  # The paths the Worker gates itself (constellation apps/lights-web/worker/index.ts, session.ts, apple.ts, pages.ts).
  lights_prod_open_paths = [
    "${local.lights_prod_hostname}/api/v1/*",
    "${local.lights_prod_hostname}/privacy",
    "${local.lights_prod_hostname}/support",
    "${local.lights_prod_hostname}/v/*",
  ]

  lights_prod_buckets = ["lights-gear-photos-prod", "lights-receipts-prod", "lights-own-shows-prod", "lights-backups-prod"]

  lights_prod_worker_env = merge(
    {
      LIGHTS_TOKEN_KEY             = random_bytes.lights_prod_token_key.hex
      ACCESS_TEAM_DOMAIN           = local.browser_manager_issuer
      APPLE_BUNDLE_ID              = local.lights_bundle_id
      LIGHTS_AWS_ACCESS_KEY_ID     = aws_iam_access_key.lights_vision_worker_prod.id
      LIGHTS_AWS_SECRET_ACCESS_KEY = aws_iam_access_key.lights_vision_worker_prod.secret
      LIGHTS_BEDROCK_REGION        = local.bedrock_haiku_region
      LIGHTS_BEDROCK_MODEL         = local.bedrock_haiku_profile
    },
    # Photos of your gear and a house's own sequences: production's own archives and key (lights-prod-archives.tf).
    local.lights_prod_archive_secrets,
    # Deletions: production's own ledger and signing key (lights-erasure.tf).
    local.lights_erasure_secrets["prod"],
    # The audience of the host's application, which exists from step 2.
    local.lights_prod_domain ? { ACCESS_AUD = cloudflare_zero_trust_access_application.lights_prod[0].aud } : {},
    # Receipts by email: production's own parser and address (lights-receipts-prod.tf).
    local.lights_prod_receipts_env,
    # The agent server: the secret it shares with the site, and its address once it has one (lights-mcp-prod.tf).
    local.lights_mcp_prod_site_secrets,
    # Whose an old sign-in is: production's own records and key, once its switch is on (lights-owners.tf).
    lookup(local.lights_owners_secrets, "prod", {}),
  )
}

# ------------------------------------------------------------------------------------------------ buckets
resource "cloudflare_r2_bucket" "lights_prod" {
  for_each      = toset(local.lights_prod_buckets)
  account_id    = var.cloudflare_account_id
  name          = each.key
  location      = "wnam"
  storage_class = "Standard"

  # People's photos, emails, sequences and backups; never destroyed by a plan.
  lifecycle {
    prevent_destroy = true
  }
}

# No public bucket domain: the Worker is the only way in.
resource "cloudflare_r2_managed_domain" "lights_prod" {
  for_each    = toset(local.lights_prod_buckets)
  account_id  = var.cloudflare_account_id
  bucket_name = cloudflare_r2_bucket.lights_prod[each.key].name
  enabled     = false
}

# The nightly backup expires as staging's does (lights-backups.tf): kept 30 days, gone at 31, the bound for the privacy
# policy's "deleted within 30 days, backups included". The same rules, and staging's lifecycle checks them.
resource "cloudflare_r2_bucket_lifecycle" "lights_prod_backups" {
  account_id  = var.cloudflare_account_id
  bucket_name = cloudflare_r2_bucket.lights_prod["lights-backups-prod"].name
  rules       = local.lights_backups_lifecycle_rules
}

# ------------------------------------------------------------------------------------------------ the photo reader's key
# Its own user, never staging's (lights-vision.tf's precondition keeps staging's key in staging's container).
resource "aws_iam_user" "lights_vision_worker_prod" {
  name = "lights-vision-worker-prod"
  tags = { Name = "lights-vision-worker-prod", Project = "constellation-lights" }
}

resource "aws_iam_user_policy" "lights_vision_worker_prod" {
  name   = "invoke-claude-haiku-5-5"
  user   = aws_iam_user.lights_vision_worker_prod.name
  policy = jsonencode({ Version = "2012-10-17", Statement = local.bedrock_haiku_statements })
}

resource "aws_iam_access_key" "lights_vision_worker_prod" {
  user = aws_iam_user.lights_vision_worker_prod.name
}

# ------------------------------------------------------------------------------------------------ secrets
resource "random_bytes" "lights_prod_token_key" {
  length = 32
}

# The container itself is workers-prod-secrets.tf's (local.workers_prod_secret_containers["lights/terraform"]).
resource "aws_secretsmanager_secret_version" "lights_prod" {
  secret_id     = aws_secretsmanager_secret.workers_prod["lights/terraform"].id
  secret_string = jsonencode(local.lights_prod_worker_env)

  # A loader can read the new secret version as soon as it exists, even during a partial apply. So it waits for the
  # archives, the ledger and the job that reads the ledger.
  depends_on = [
    aws_iam_user_policy.lights_erasure_worker,
    aws_iam_user_policy.lights_prod_archives,
    aws_s3_bucket_lifecycle_configuration.lights_erasure,
    aws_s3_bucket_lifecycle_configuration.lights_prod_archives,
    aws_s3_bucket_ownership_controls.lights_erasure,
    aws_s3_bucket_ownership_controls.lights_prod_archives,
    aws_s3_bucket_policy.lights_erasure,
    aws_s3_bucket_policy.lights_prod_archives,
    aws_s3_bucket_server_side_encryption_configuration.lights_erasure,
    aws_s3_bucket_server_side_encryption_configuration.lights_prod_archives,
    aws_s3_bucket_versioning.lights_erasure,
    aws_scheduler_schedule.lights_erasure,
    # Receipts by email: its settings change nothing this version depends on by reference when they are routed, so it
    # waits for the key's grant and the mail rule by name.
    aws_iam_user_policy.lights_vision_worker_prod_receipts,
    cloudflare_email_routing_rule.lights_receipts_prod,
    # The key's second copy is written before the Worker can get it.
    aws_secretsmanager_secret_version.lights_owners,
  ]

  lifecycle {
    precondition {
      condition     = alltrue([for k, v in local.lights_prod_worker_env : can(regex("^[A-Z][A-Z0-9_]*$", k)) && trimspace(v) != ""])
      error_message = "Every lights-prod Worker variable needs a name in capitals and a non-empty value (lights-prod.tf)."
    }
  }
}

# ------------------------------------------------------------------------------------------------ the Worker's URLs: off
import {
  for_each = local.lights_prod_domain ? toset([local.lights_prod_worker]) : toset([])
  to       = cloudflare_workers_script_subdomain.lights_prod[each.key]
  id       = "${var.cloudflare_account_id}/${each.key}"
}

resource "cloudflare_workers_script_subdomain" "lights_prod" {
  for_each         = local.lights_prod_domain ? toset([local.lights_prod_worker]) : toset([])
  account_id       = var.cloudflare_account_id
  script_name      = each.key
  enabled          = false
  previews_enabled = false
}

# ------------------------------------------------------------------------------------------------ the domain
# Made after the Worker's URLs are off. Until the host's own application exists (next), the previews wildcard's GitHub
# login covers the host, so the Worker is never open.
resource "cloudflare_workers_custom_domain" "lights_prod" {
  count      = local.lights_prod_domain ? 1 : 0
  account_id = var.cloudflare_account_id
  zone_id    = var.dolphin_zone_id
  hostname   = local.lights_prod_hostname
  service    = local.lights_prod_worker
  depends_on = [cloudflare_workers_script_subdomain.lights_prod]
}

# ------------------------------------------------------------------------------------------------ Access
resource "cloudflare_zero_trust_access_service_token" "lights_prod_smoke" {
  account_id = var.cloudflare_account_id
  name       = "constellation-lights-prod-smoke"
  duration   = "8760h"
}

resource "cloudflare_zero_trust_access_policy" "lights_prod_smoke" {
  account_id       = var.cloudflare_account_id
  name             = "Lights production smoke"
  decision         = "non_identity"
  session_duration = "24h"
  include          = [{ service_token = { token_id = cloudflare_zero_trust_access_service_token.lights_prod_smoke.id } }]
}

# The public launch (lights_prod_public): anyone who signs in, with an email code or another of the team's providers.
resource "cloudflare_zero_trust_access_policy" "lights_prod_public" {
  count      = local.lights_prod_public ? 1 : 0
  account_id = var.cloudflare_account_id
  name       = "Lights production: anyone signed in (the public launch)"
  decision   = "allow"
  include    = [{ everyone = {} }]
}

# The host: the web page, /native/login (the phone's email sign-in) and every /api route outside /api/v1. Declared with
# every policy, never left out: an application with no policy attached lets every request through.
resource "cloudflare_zero_trust_access_application" "lights_prod" {
  count            = local.lights_prod_domain ? 1 : 0
  account_id       = var.cloudflare_account_id
  name             = "Lights production"
  type             = "self_hosted"
  domain           = local.lights_prod_hostname
  session_duration = "24h"

  destinations = [{ type = "public", uri = local.lights_prod_hostname }]

  policies = concat(
    [
      { id = cloudflare_zero_trust_access_policy.cc_games_allowed.id, precedence = 1 },
      { id = cloudflare_zero_trust_access_policy.workers_stage_agents.id, precedence = 2 },
      { id = cloudflare_zero_trust_access_policy.lights_prod_smoke.id, precedence = 3 },
    ],
    # The erasure job asks /api/health what the site still owes (lights-erasure.tf). Before the public policy, so the
    # numbers run without a gap whether that one is there or not.
    [{ id = cloudflare_zero_trust_access_policy.lights_erasure["prod"].id, precedence = 4 }],
    [for p in cloudflare_zero_trust_access_policy.lights_prod_public : { id = p.id, precedence = 5 }],
  )

  depends_on = [cloudflare_workers_custom_domain.lights_prod]
}

resource "cloudflare_zero_trust_access_policy" "lights_prod_open_paths" {
  count      = local.lights_prod_bypass ? 1 : 0
  account_id = var.cloudflare_account_id
  name       = "Lights production: the paths the Worker gates itself (public)"
  decision   = "bypass"
  include    = [{ everyone = {} }]
}

# A more specific path application wins over the host's. Only once the host is the Worker's (the record, the custom
# domain) and its application exists: without them the name would fall to the previews tunnel, which must never be
# public.
resource "cloudflare_zero_trust_access_application" "lights_prod_open_paths" {
  count        = local.lights_prod_bypass ? 1 : 0
  account_id   = var.cloudflare_account_id
  name         = "Lights production: phone, store pages and visitor page"
  type         = "self_hosted"
  domain       = local.lights_prod_open_paths[0]
  destinations = [for uri in local.lights_prod_open_paths : { type = "public", uri = uri }]

  policies = [{ id = cloudflare_zero_trust_access_policy.lights_prod_open_paths[0].id, precedence = 1 }]

  depends_on = [cloudflare_workers_custom_domain.lights_prod, cloudflare_zero_trust_access_application.lights_prod]

  lifecycle {
    precondition {
      condition     = local.lights_prod_domain
      error_message = "The paths skip Access only once the host is the Worker's (lights_prod_domain, lights-prod.tf's ORDER)."
    }
  }
}

# ------------------------------------------------------------------------------------------------ the smoke
resource "github_actions_environment_secret" "lights_prod_smoke_id" {
  provider        = github.agents_md
  repository      = "constellation"
  environment     = github_repository_environment.workers_deploy_ejc3["constellation"].environment
  secret_name     = "PROD_ACCESS_CLIENT_ID"
  plaintext_value = cloudflare_zero_trust_access_service_token.lights_prod_smoke.client_id
}

resource "github_actions_environment_secret" "lights_prod_smoke_secret" {
  provider        = github.agents_md
  repository      = "constellation"
  environment     = github_repository_environment.workers_deploy_ejc3["constellation"].environment
  secret_name     = "PROD_ACCESS_CLIENT_SECRET"
  plaintext_value = cloudflare_zero_trust_access_service_token.lights_prod_smoke.client_secret
}

# Not a credential: production exists to deploy to (step 1's buckets, the backups' expiry and the container), so
# constellation's deploy-lights-web makes lights-prod from its next run; before this, it skips production with a warning
# rather than failing on a missing bucket. Its job runs in this environment, where `vars.` reads environment variables.
resource "github_actions_environment_variable" "lights_prod_enabled" {
  provider      = github.agents_md
  repository    = "constellation"
  environment   = github_repository_environment.workers_deploy_ejc3["constellation"].environment
  variable_name = "LIGHTS_PROD_ENABLED"
  value         = "true"

  depends_on = [cloudflare_r2_bucket.lights_prod, cloudflare_r2_bucket_lifecycle.lights_prod_backups, aws_secretsmanager_secret_version.lights_prod]
}

# Not a credential: the site the smoke walks, once the paths are open (step 3). Before it, the deploy says production
# has no address yet.
resource "github_actions_environment_variable" "lights_prod_url" {
  count         = local.lights_prod_bypass ? 1 : 0
  provider      = github.agents_md
  repository    = "constellation"
  environment   = github_repository_environment.workers_deploy_ejc3["constellation"].environment
  variable_name = "LIGHTS_PROD_URL"
  value         = "https://${local.lights_prod_hostname}/"

  depends_on = [cloudflare_zero_trust_access_application.lights_prod_open_paths]
}

output "lights_prod" {
  description = "The Lights production site: its host, its Worker, its buckets and the secrets container's name (no values)."
  value = {
    url       = "https://${local.lights_prod_hostname}/"
    worker    = local.lights_prod_worker
    domain    = local.lights_prod_domain
    bypass    = local.lights_prod_bypass
    public    = local.lights_prod_public
    buckets   = local.lights_prod_buckets
    container = aws_secretsmanager_secret.workers_prod["lights/terraform"].name
  }
}
