# ---------------------------------------------------------------------------------
# VEX Watch (dolphin-labs-hq/dolphin-labs apps/vex-watch, docs/vex-watch): a private scouting site for one
# VEX V5RC robotics team, on the Cloudflare Worker `vex-watch`. It shows minors (match video, pit photos),
# so nothing of it is reachable without Access. The same split as claw-master-dashboard-site.tf: dolphin-labs'
# deploy workflow (deploy-vex-watch.yml, Wrangler with the shared deploy token) owns the Worker's code; this
# file owns what the deploy must not:
#
#   1. Cloudflare Access on the Worker itself (a worker destination: workers.dev and preview URLs alike), with
#      this account's Google and one-time PIN identity providers. Its policy admits the owner and the people
#      named for it: the optional `vex_watch` list in people/addresses (the team's families). Never in git.
#   2. The app's own allowlist: the Worker checks the Access assertion again against the KV namespace below
#      (binding ACCESS_CONFIG, key allowed-emails), written by Terraform from the same list, so
#      people/addresses is the one place to add or remove a person. Key owner-email names the owner alone, who
#      may delete anyone's upload.
#   3. A service token for this box's agents (the site's smoke check after a deploy), stored in
#      vex-watch/agent-access like the dashboard's.
#   4. The R2 bucket for the group's photos and videos: private, no r2.dev address, no custom domain. The
#      Worker binds it as MEDIA and serves it only after the same check.
#   5. The Worker's URL switches, which turn on only after Access covers it.
#   6. A service token for the outside reconciliation check (dolphin-labs#5742), which runs in the Dolphin account and
#      reads the site's results. Its client id goes on the Worker's readers list (KV key service-readers), which lets
#      it GET the event list, an event and Status, nothing else; its value goes to that account (below).
#
# ORDER, as for the dashboard, because Access's destination is the Worker's id, which exists only after the
# first deploy:
#   1. dolphin-labs deploys with workers_dev and preview_urls false (already so in apps/vex-watch/wrangler.jsonc):
#      the Worker exists with no URL. Nothing per-Worker below is created while the id is empty.
#   2. Set id with urls = false and apply: Access adopts the Worker; nothing becomes reachable.
#   3. Set urls = true here and workers_dev true in the Worker's wrangler.jsonc; apply. Done 2026-12-12: step 2
#      applied clean (/infra/applied-status at #1343's merge), so the URL opens only behind Access.
# Never reverse 2 and 3.
#
# The Worker's own bindings (the KV namespace id, the Access audience tag) are known only to this state, which dev
# boxes cannot read, so Terraform publishes them in vex-watch/bindings (below) for the box that deploys the Worker.
# ---------------------------------------------------------------------------------

locals {
  vex_watch_worker_list = [
    { name = "vex-watch", id = "b9af0dc45df4409eaf255c0434ff52b3", urls = true },
  ]
  vex_watch_workers = { for w in local.vex_watch_worker_list : w.name => w if w.id != "" }

  # The ONE list: the owner, then the vex_watch people. Unmarked part by part, as people.tf explains.
  vex_watch_people = concat([nonsensitive(local.people.owner)], try(nonsensitive(local.people.vex_watch), []))

  vex_watch_media_bucket = "vex-watch-media"
}

resource "cloudflare_zero_trust_access_policy" "vex_watch_people" {
  account_id       = var.cloudflare_account_id
  name             = "VEX Watch: the team"
  decision         = "allow"
  session_duration = "720h" # a month: phones in a gym should not be asked to sign in again mid-event

  include = [for e in local.vex_watch_people : { email = { email = e } }]
}

resource "cloudflare_workers_kv_namespace" "vex_watch_config" {
  account_id = var.cloudflare_account_id
  title      = "vex-watch-config"

  lifecycle {
    # The Worker binds this id; a replacement would admit nobody until a redeploy.
    prevent_destroy = true
  }
}

resource "cloudflare_workers_kv" "vex_watch_allowed_emails" {
  account_id   = var.cloudflare_account_id
  namespace_id = cloudflare_workers_kv_namespace.vex_watch_config.id
  key_name     = "allowed-emails"
  # Comma-separated. Sensitive: a plan shows that the list changed, never the addresses.
  value = sensitive(join(",", local.vex_watch_people))
}

# The owner's address, alone: the Worker lets the owner delete anyone's upload (dolphin-labs#5672, DESIGN.md
# "Privacy": "Anyone can delete their own; the owner can delete anything"). Without this key the Worker allows
# only own deletes: it fails closed.
resource "cloudflare_workers_kv" "vex_watch_owner_email" {
  account_id   = var.cloudflare_account_id
  namespace_id = cloudflare_workers_kv_namespace.vex_watch_config.id
  key_name     = "owner-email"
  value        = sensitive(local.people.owner)
}

resource "cloudflare_zero_trust_access_service_token" "vex_watch_agents" {
  account_id = var.cloudflare_account_id
  name       = "vex-watch-agents"
  duration   = "8760h"

  lifecycle {
    create_before_destroy = true
  }
}

resource "cloudflare_zero_trust_access_policy" "vex_watch_agents" {
  account_id       = var.cloudflare_account_id
  name             = "VEX Watch: metal-box agents"
  decision         = "non_identity"
  session_duration = "24h"

  include = [{
    service_token = {
      token_id = cloudflare_zero_trust_access_service_token.vex_watch_agents.id
    }
  }]
}

# The outside reconciliation check (dolphin-labs web/lib/reconcile/vexResults.ts, #5742): every 5 minutes on an event
# day, the dolphin-reconcile function in the Dolphin account compares the site's results with VEX's own API. Access
# admits this token; the Worker lets it read only because its client id is in service-readers, and only the event list,
# one event and Status (dolphin-labs apps/vex-watch src/http.ts READER_PATHS). The agents' token above is not on that
# list. ROTATE with `terraform apply -replace=cloudflare_zero_trust_access_service_token.vex_watch_reconcile`: the same
# apply rewrites the KV key and the Dolphin account's secret. If it expires, the check goes blind and alarms.
resource "cloudflare_zero_trust_access_service_token" "vex_watch_reconcile" {
  account_id = var.cloudflare_account_id
  name       = "vex-watch-reconcile"
  duration   = "8760h"

  lifecycle {
    create_before_destroy = true
  }
}

resource "cloudflare_zero_trust_access_policy" "vex_watch_reconcile" {
  account_id       = var.cloudflare_account_id
  name             = "VEX Watch: the reconciliation check"
  decision         = "non_identity"
  session_duration = "24h"

  include = [{
    service_token = {
      token_id = cloudflare_zero_trust_access_service_token.vex_watch_reconcile.id
    }
  }]
}

# The Worker's readers list: client ids, comma-separated. Missing or empty, no service token may read (it fails closed).
resource "cloudflare_workers_kv" "vex_watch_service_readers" {
  account_id   = var.cloudflare_account_id
  namespace_id = cloudflare_workers_kv_namespace.vex_watch_config.id
  key_name     = "service-readers"
  value        = cloudflare_zero_trust_access_service_token.vex_watch_reconcile.client_id
}

# The token's value, for the check: vex-watch/reconcile-access in the Dolphin account (JSON {client_id, client_secret}).
# The container and who may read it (the dolphin-reconcile function alone) are dolphin-aws's; this writes only its value,
# through aws.dolphin, as dolphin-labs-live-logs.tf does. Until dolphin-aws creates the container nothing is written, and
# the next apply after it writes the value.
locals {
  vex_watch_reconcile_secret = "vex-watch/reconcile-access"
}

data "aws_secretsmanager_secrets" "vex_watch_reconcile" {
  provider = aws.dolphin
  filter {
    name   = "name"
    values = [local.vex_watch_reconcile_secret]
  }
}

locals {
  # ListSecrets matches the name as a prefix; only the exact name turns this on.
  vex_watch_reconcile_secret_ready = contains(data.aws_secretsmanager_secrets.vex_watch_reconcile.names, local.vex_watch_reconcile_secret)
}

resource "aws_secretsmanager_secret_version" "vex_watch_reconcile" {
  provider  = aws.dolphin
  count     = local.vex_watch_reconcile_secret_ready ? 1 : 0
  secret_id = local.vex_watch_reconcile_secret
  secret_string = jsonencode({
    client_id     = cloudflare_zero_trust_access_service_token.vex_watch_reconcile.client_id
    client_secret = cloudflare_zero_trust_access_service_token.vex_watch_reconcile.client_secret
  })
}

resource "aws_secretsmanager_secret" "vex_watch_agent_access" {
  name        = "vex-watch/agent-access"
  description = "Cloudflare Access service token for fcvm-metal-arm's agents to check the VEX Watch site (client_id, client_secret)"
  tags        = { Name = "vex-watch/agent-access", Managed = "terraform" }
}

resource "aws_secretsmanager_secret_version" "vex_watch_agent_access" {
  secret_id = aws_secretsmanager_secret.vex_watch_agent_access.id
  secret_string = jsonencode({
    client_id     = cloudflare_zero_trust_access_service_token.vex_watch_agents.client_id
    client_secret = cloudflare_zero_trust_access_service_token.vex_watch_agents.client_secret
  })
}

# fcvm-metal-arm's read is granted in assume-constellation-terraform (constellation-account.tf, ReadTheMiniSshTokens),
# pinned to its instance with ec2:SourceInstanceARN: the token passes the site's sign-in, and fcvm-metal-x86 shares
# dev-server-role. Not on the role itself (its inline policies are at IAM's 10,240-character limit), and not as an allow
# here (a secret's policy accepts only aws: and secretsmanager: condition keys, so it cannot pin an instance; the first
# apply found that). This policy only refuses everyone else.
resource "aws_secretsmanager_secret_policy" "vex_watch_agent_access" {
  secret_arn = aws_secretsmanager_secret.vex_watch_agent_access.arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationAndDevBox"
      Effect    = "Deny"
      Principal = "*"
      Action    = "secretsmanager:GetSecretValue"
      Resource  = aws_secretsmanager_secret.vex_watch_agent_access.arn
      Condition = { ArnNotLike = { "aws:PrincipalArn" = concat(local.games_mp_admin_principals, [aws_iam_role.dev_server.arn]) } }
    }]
  })
}

# What dolphin-labs' apps/vex-watch/wrangler.jsonc needs to bind and check, none of it secret: a namespace id names
# a namespace, the audience tag is in every Access token the Worker receives, the issuer and bucket name are public.
# A secret rather than an SSM parameter only because fcvm-metal-arm already reads secrets through
# ReadTheMiniSshTokens (constellation-account.tf), and dev-server-role has no room for another statement.
resource "aws_secretsmanager_secret" "vex_watch_bindings" {
  name        = "vex-watch/bindings"
  description = "VEX Watch Worker bindings for dolphin-labs apps/vex-watch (KV namespace id, Access aud, issuer, R2 bucket); not secret"
  tags        = { Name = "vex-watch/bindings", Managed = "terraform" }
}

resource "aws_secretsmanager_secret_version" "vex_watch_bindings" {
  secret_id = aws_secretsmanager_secret.vex_watch_bindings.id
  secret_string = jsonencode({
    kv_namespace_id = cloudflare_workers_kv_namespace.vex_watch_config.id
    access_aud      = { for name, app in cloudflare_zero_trust_access_application.vex_watch : name => app.aud }
    access_issuer   = "https://ejc3.cloudflareaccess.com"
    media_bucket    = local.vex_watch_media_bucket
  })
}

resource "cloudflare_zero_trust_access_application" "vex_watch" {
  for_each         = local.vex_watch_workers
  account_id       = var.cloudflare_account_id
  name             = "VEX Watch"
  type             = "self_hosted"
  session_duration = "720h"

  lifecycle {
    # A replacement gets a new audience tag, and the Worker refuses everyone until its CF_ACCESS_AUD is set again.
    prevent_destroy = true
  }

  destinations = [{
    type      = "worker"
    worker_id = each.value.id
  }]

  allowed_idps = concat(
    cloudflare_zero_trust_access_identity_provider.google[*].id,
    [cloudflare_zero_trust_access_identity_provider.onetimepin.id],
  )

  policies = [
    { id = cloudflare_zero_trust_access_policy.vex_watch_people.id, precedence = 1 },
    { id = cloudflare_zero_trust_access_policy.vex_watch_agents.id, precedence = 2 },
    { id = cloudflare_zero_trust_access_policy.vex_watch_reconcile.id, precedence = 3 },
  ]
}

import {
  for_each = local.vex_watch_workers
  to       = cloudflare_workers_script_subdomain.vex_watch[each.key]
  id       = "${var.cloudflare_account_id}/${each.key}"
}

resource "cloudflare_workers_script_subdomain" "vex_watch" {
  for_each         = local.vex_watch_workers
  account_id       = var.cloudflare_account_id
  script_name      = each.key
  enabled          = each.value.urls
  previews_enabled = false

  depends_on = [
    cloudflare_workers_subdomain.cc_games,
    cloudflare_zero_trust_access_application.vex_watch,
  ]
}

# The group's photos and videos. Kept until a person deletes them (the site's own delete); no expiry rule.
resource "cloudflare_r2_bucket" "vex_watch_media" {
  account_id = var.cloudflare_account_id
  name       = local.vex_watch_media_bucket
  location   = "wnam"

  lifecycle {
    prevent_destroy = true
  }
}

resource "cloudflare_r2_managed_domain" "vex_watch_media" {
  account_id  = var.cloudflare_account_id
  bucket_name = cloudflare_r2_bucket.vex_watch_media.name
  enabled     = false
}

output "vex_watch" {
  description = "What the VEX Watch Worker needs (dolphin-labs docs/vex-watch)"
  value = {
    workers = { for w in local.vex_watch_worker_list : w.name => {
      url = w.urls ? "https://${w.name}.${cloudflare_workers_subdomain.cc_games.subdomain}.workers.dev" : "no public URL"
      cf_access_aud = try(
        cloudflare_zero_trust_access_application.vex_watch[w.name].aud,
        "not yet: set the Worker id (step 2)",
      )
    } }
    cf_access_team_domain     = trimsuffix(local.cf_access_callback, "/cdn-cgi/access/callback")
    allowlist_kv_namespace_id = cloudflare_workers_kv_namespace.vex_watch_config.id
    media_bucket              = cloudflare_r2_bucket.vex_watch_media.name
    agent_access_secret       = aws_secretsmanager_secret.vex_watch_agent_access.name
    # Whether the reconciliation check's token is written to the Dolphin account (false until dolphin-aws makes it).
    reconcile_access_secret         = local.vex_watch_reconcile_secret
    reconcile_access_secret_written = local.vex_watch_reconcile_secret_ready
  }
}
