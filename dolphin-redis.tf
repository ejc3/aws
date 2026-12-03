# dolphin-redis.tf: what this repository still owns of the Dolphin sites' Redis. The store itself runs on ECS Fargate in the
# Dolphin account, built by dolphin-labs-hq/dolphin-aws (redis.tf there): Valkey on EFS, serverless-redis-http for
# production (db 0) and staging (db 1), and cloudflared, in one task, since 2026-10-15 11:55 UTC. (Before that it ran on a
# t4g.micro built here, retired on 2026-10-16 once ECS had served a day cleanly.)
#
# What stays here, because it is Cloudflare's and Cloudflare credentials stay off the dev boxes (owner, 2026-10-12):
#   the shared tunnel and its ingress (kv.gamesworthwatching.com -> 127.0.0.1:8079, kv-stage -> :8078: the task's REST
#   servers), staging's own tunnel (dolphin-redis-stage, kv-stage only), the two DNS records, the two REST tokens, and
#   three secrets in the Dolphin account: dolphin-redis/instance (production's task and the probe), dolphin-redis/stage
#   (staging's task) and dolphin-redis/clients (the consumers).
# The REST token is the only credential, exactly as with Upstash. The hostnames are on gamesworthwatching.com and not
# dolphin-labs.dev because *.dolphin-labs.dev is behind an Access application for people. Nothing here trusts or reaches
# back into this account.
#
# Staging gets a tunnel, a task and a Valkey of its own (dolphin-labs#2300, 2026-12-02): a staging-only load test at
# 300-600 rps put srh-stage and the shared cloudflared at the shared task's whole 0.5 vCPU, and production's probe took
# 7.2 s. One server also meant one maxmemory and one keyspace: db numbers are not a boundary (serverless-redis-http
# passes FLUSHALL, SELECT and CONFIG through). The move, in order:
#   1. this file creates `dolphin-redis-stage` (tunnel) and `dolphin-redis/stage` (its connector token and the staging
#      REST token, the same token as today), with local.dolphin_redis_stage_own_tunnel = false: nothing moves yet;
#   2. dolphin-aws starts the staging task (redis-stage.tf there), which dials this tunnel;
#   3. local.dolphin_redis_stage_own_tunnel = true: kv-stage's DNS points at the new tunnel. The shared tunnel still
#      routes kv-stage, so no request falls between the two while the record changes. Staging's Worker keeps its URL and
#      token; its data starts empty on the new server (db 1 held 15 keys on 2026-12-02: probe keys, app-health minutes
#      and standings its polls write again, and one local-development subscriptions hash; nothing acknowledged);
#   4. local.dolphin_redis_shared_serves_stage = false: the shared tunnel stops routing kv-stage, with dolphin-aws's
#      redis_prod_serves_stage = false (srh-stage leaves production's task) in a window with no live game. The probe
#      keeps reading stage_token from dolphin-redis/instance. Production's Valkey still holds staging's old db 1: of its
#      15 keys all expire within 7 days but `gww:local:subscriptions` (no TTL, about 3 KB), which is deleted then
#      (`valkey-cli -n 1 DEL gww:local:subscriptions` through ECS Exec on production's task), leaving db 1 empty.
#      A plan refuses step 4 before step 3 (the precondition on the shared tunnel's config).
#
# Production also gets a cache store that evicts (dolphin-labs#1937): a second Valkey on a task of its own
# (dolphin-aws redis-cache.tf, allkeys-lru, nothing saved), behind its own tunnel `dolphin-redis-cache` and
# kv-cache.gamesworthwatching.com. The sites send it only keys the next read rebuilds; acknowledged state stays on
# production's noeviction server. Here: the tunnel, its DNS, a REST token, `dolphin-redis/cache` (what that task reads)
# and `cache_token` in dolphin-redis/instance (for the probe). Consumers get it as KV_CACHE_REST_API_URL /
# KV_CACHE_REST_API_TOKEN, in dolphin-redis/clients' `prod` entry; until they are given them nothing reads it.
#
# Consumers take the URL and token from `dolphin-redis/clients` in the Dolphin account (one JSON per environment):
# the production Worker (through vercel-env/dolphin-labs/production, its secrets' source), the staging Worker
# (workers-stage/dolphin-labs), the news pass (dolphin-labs/news) and the dolphin-labs repository's KV_REST_API_* secrets.
# Rotating a token: AGENTS.md, "The Dolphin Redis".

locals {
  dolphin_redis = {
    prod  = { host = "kv.gamesworthwatching.com", port = 8079, db = 0 }
    stage = { host = "kv-stage.gamesworthwatching.com", port = 8078, db = 1 }
  }
  # Step 3 of the move above (kv-stage's DNS): on since dolphin-aws's redis-stage service ran with its connector
  # registered on dolphin-redis-stage (2026-12-03). Back to false sends kv-stage to the shared tunnel, which still routes
  # it until step 4.
  dolphin_redis_stage_own_tunnel = true
  # Step 4 (the shared tunnel's route for kv-stage): off once step 3 is live, in the same no-game window as dolphin-aws's
  # redis_prod_serves_stage = false. Back to true (with that) is the rollback.
  dolphin_redis_shared_serves_stage = false
  dolphin_redis_shared_hosts        = local.dolphin_redis_shared_serves_stage ? local.dolphin_redis : { prod = local.dolphin_redis.prod }
  # Production's cache store (dolphin-aws redis-cache.tf): its REST server's port in that task.
  dolphin_redis_cache = { host = "kv-cache.gamesworthwatching.com", port = 8077 }
}

resource "random_password" "dolphin_redis_token" {
  for_each = local.dolphin_redis
  length   = 48
  special  = false
}

# ----------------------------------------------------------------------------------------------------- Cloudflare side

resource "cloudflare_zero_trust_tunnel_cloudflared" "dolphin_redis" {
  account_id = var.cloudflare_account_id
  name       = "dolphin-redis"
  config_src = "cloudflare"
}

resource "cloudflare_zero_trust_tunnel_cloudflared_config" "dolphin_redis" {
  account_id = var.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.dolphin_redis.id
  config = {
    ingress = concat(
      [for env, r in local.dolphin_redis_shared_hosts : { hostname = r.host, service = "http://127.0.0.1:${r.port}" }],
      [{ service = "http_status:404" }],
    )
  }
  lifecycle {
    precondition {
      condition     = local.dolphin_redis_shared_serves_stage || local.dolphin_redis_stage_own_tunnel
      error_message = "Step 4 (dolphin_redis_shared_serves_stage = false) needs step 3 first (dolphin_redis_stage_own_tunnel = true): kv-stage would point at a tunnel that no longer routes it."
    }
  }
}

resource "cloudflare_dns_record" "dolphin_redis" {
  for_each   = local.dolphin_redis
  zone_id    = var.gww_zone_id
  name       = each.value.host
  type       = "CNAME"
  content    = "${each.key == "stage" && local.dolphin_redis_stage_own_tunnel ? cloudflare_zero_trust_tunnel_cloudflared.dolphin_redis_stage.id : cloudflare_zero_trust_tunnel_cloudflared.dolphin_redis.id}.cfargotunnel.com"
  proxied    = true
  ttl        = 1
  comment    = "Dolphin Redis REST (${each.key}); dolphin-redis.tf"
  depends_on = [cloudflare_zero_trust_tunnel_cloudflared_config.dolphin_redis, cloudflare_zero_trust_tunnel_cloudflared_config.dolphin_redis_stage]
}

data "cloudflare_zero_trust_tunnel_cloudflared_token" "dolphin_redis" {
  account_id = var.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.dolphin_redis.id
}

# Staging's own tunnel, served by staging's own task (dolphin-aws redis-stage.tf): no load on staging can reach
# production's connector, REST server, CPU or Valkey.
resource "cloudflare_zero_trust_tunnel_cloudflared" "dolphin_redis_stage" {
  account_id = var.cloudflare_account_id
  name       = "dolphin-redis-stage"
  config_src = "cloudflare"
}

resource "cloudflare_zero_trust_tunnel_cloudflared_config" "dolphin_redis_stage" {
  account_id = var.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.dolphin_redis_stage.id
  config = {
    ingress = [
      { hostname = local.dolphin_redis.stage.host, service = "http://127.0.0.1:${local.dolphin_redis.stage.port}" },
      { service = "http_status:404" },
    ]
  }
}

data "cloudflare_zero_trust_tunnel_cloudflared_token" "dolphin_redis_stage" {
  account_id = var.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.dolphin_redis_stage.id
}

# Production's cache store's own tunnel, served by its own task (dolphin-aws redis-cache.tf).
resource "random_password" "dolphin_redis_cache_token" {
  length  = 48
  special = false
}

resource "cloudflare_zero_trust_tunnel_cloudflared" "dolphin_redis_cache" {
  account_id = var.cloudflare_account_id
  name       = "dolphin-redis-cache"
  config_src = "cloudflare"
}

resource "cloudflare_zero_trust_tunnel_cloudflared_config" "dolphin_redis_cache" {
  account_id = var.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.dolphin_redis_cache.id
  config = {
    ingress = [
      { hostname = local.dolphin_redis_cache.host, service = "http://127.0.0.1:${local.dolphin_redis_cache.port}" },
      { service = "http_status:404" },
    ]
  }
}

resource "cloudflare_dns_record" "dolphin_redis_cache" {
  zone_id    = var.gww_zone_id
  name       = local.dolphin_redis_cache.host
  type       = "CNAME"
  content    = "${cloudflare_zero_trust_tunnel_cloudflared.dolphin_redis_cache.id}.cfargotunnel.com"
  proxied    = true
  ttl        = 1
  comment    = "Dolphin Redis REST (production's cache store); dolphin-redis.tf"
  depends_on = [cloudflare_zero_trust_tunnel_cloudflared_config.dolphin_redis_cache]
}

data "cloudflare_zero_trust_tunnel_cloudflared_token" "dolphin_redis_cache" {
  account_id = var.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.dolphin_redis_cache.id
}

# ---------------------------------------------------------------------------------------------- Dolphin account side

# What the Redis task reads at start (dolphin-aws redis.tf): the connector token and both REST tokens. The name is kept from
# the instance it was made for; renaming would replace it.
resource "aws_secretsmanager_secret" "dolphin_redis_instance" {
  provider                = aws.dolphin
  name                    = "dolphin-redis/instance"
  description             = "Dolphin Redis instance: tunnel connector token and the two REST tokens (dolphin-redis.tf in ejc3/aws)"
  recovery_window_in_days = 7
}

resource "aws_secretsmanager_secret_version" "dolphin_redis_instance" {
  provider  = aws.dolphin
  secret_id = aws_secretsmanager_secret.dolphin_redis_instance.id
  secret_string = jsonencode({
    tunnel_token = data.cloudflare_zero_trust_tunnel_cloudflared_token.dolphin_redis.token
    prod_token   = random_password.dolphin_redis_token["prod"].result
    stage_token  = random_password.dolphin_redis_token["stage"].result
    # Read by the probe only (dolphin-aws monitoring.tf); the cache task reads dolphin-redis/cache.
    cache_token = random_password.dolphin_redis_cache_token.result
  })
}

# What the cache store's task reads (dolphin-aws redis-cache.tf): its own connector token and the cache's REST token only.
resource "aws_secretsmanager_secret" "dolphin_redis_cache" {
  provider                = aws.dolphin
  name                    = "dolphin-redis/cache"
  description             = "Dolphin Redis cache store task: its tunnel connector token and the cache's REST token (dolphin-redis.tf in ejc3/aws)"
  recovery_window_in_days = 7
}

resource "aws_secretsmanager_secret_version" "dolphin_redis_cache" {
  provider  = aws.dolphin
  secret_id = aws_secretsmanager_secret.dolphin_redis_cache.id
  secret_string = jsonencode({
    tunnel_token = data.cloudflare_zero_trust_tunnel_cloudflared_token.dolphin_redis_cache.token
    cache_token  = random_password.dolphin_redis_cache_token.result
  })
}

# What staging's task reads (dolphin-aws redis-stage.tf): its own connector token and the staging REST token only, so the
# staging task never holds production's token.
resource "aws_secretsmanager_secret" "dolphin_redis_stage" {
  provider                = aws.dolphin
  name                    = "dolphin-redis/stage"
  description             = "Dolphin Redis staging task: its tunnel connector token and the staging REST token (dolphin-redis.tf in ejc3/aws)"
  recovery_window_in_days = 7
}

resource "aws_secretsmanager_secret_version" "dolphin_redis_stage" {
  provider  = aws.dolphin
  secret_id = aws_secretsmanager_secret.dolphin_redis_stage.id
  secret_string = jsonencode({
    tunnel_token = data.cloudflare_zero_trust_tunnel_cloudflared_token.dolphin_redis_stage.token
    stage_token  = random_password.dolphin_redis_token["stage"].result
  })
}

# What the consumers are given, per environment (administration only; copied into each consumer's own container).
resource "aws_secretsmanager_secret" "dolphin_redis_clients" {
  provider                = aws.dolphin
  name                    = "dolphin-redis/clients"
  description             = "Dolphin Redis REST URL and token per environment, for the sites' KV_REST_API_URL / KV_REST_API_TOKEN (dolphin-redis.tf in ejc3/aws)"
  recovery_window_in_days = 7
}

resource "aws_secretsmanager_secret_version" "dolphin_redis_clients" {
  provider  = aws.dolphin
  secret_id = aws_secretsmanager_secret.dolphin_redis_clients.id
  # Production's entry also carries its cache store, for the consumers that route cache keys there.
  secret_string = jsonencode({
    for env, r in local.dolphin_redis : env => merge({
      KV_REST_API_URL   = "https://${r.host}"
      KV_REST_API_TOKEN = random_password.dolphin_redis_token[env].result
      }, env == "prod" ? {
      KV_CACHE_REST_API_URL   = "https://${local.dolphin_redis_cache.host}"
      KV_CACHE_REST_API_TOKEN = random_password.dolphin_redis_cache_token.result
    } : {})
  })
}

output "dolphin_redis" {
  description = "Dolphin Redis REST hostnames (tokens: dolphin-redis/clients in the Dolphin account)"
  value       = merge({ for env, r in local.dolphin_redis : env => "https://${r.host}" }, { cache = "https://${local.dolphin_redis_cache.host}" })
}
