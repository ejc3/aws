# gamesworthwatching-zone.tf
#
# gamesworthwatching.com, registered through Cloudflare Registrar on 2026-09-05 ($10.46/yr, auto-renew on, WHOIS
# redaction, transfer lock on). Cloudflare Registrar keeps the zone's nameservers on Cloudflare, so this zone is where
# its records live.
#
# SERVED BY THE WORKER dolphin-labs-prod, and only by it. The records are proxied and two Workers routes send
# gamesworthwatching.com/* and www.gamesworthwatching.com/* to dolphin-labs-prod (web/wrangler.jsonc env.production in
# dolphin-labs-hq/dolphin-labs, deployed by its cloudflare-stage.yml; its cf-worker.mjs redirects www to the apex and
# runs the every-minute cron as a Cron Trigger). Production moved off Vercel on 2026-10-15 and the dolphin-labs Vercel
# team is retired (2026-10-18, ejc3/aws #503), so there is no Vercel rollback any more: no switch, and
# nothing here points at Vercel.
#
# NO ORIGIN, ON PURPOSE. A proxied record exists only so the routes have a hostname to match; a route answers every
# request, so the content is never contacted. The apex is the standard Workers-only placeholder, A 192.0.2.1 (TEST-NET-1,
# routes nowhere), and www is a proxied CNAME to the apex, so neither names anything outside this zone. www stays a CNAME
# because the provider replaces a record whose type changes and Cloudflare refuses an A record beside a CNAME of the same
# name: changing the type would leave www without a record between the delete and the create. The zone has no AAAA
# records for either name (kv and kv-stage are dolphin-redis.tf's tunnel records).

variable "gww_zone_id" {
  description = "Zone id for gamesworthwatching.com (registered through Cloudflare Registrar, so the zone was created automatically)"
  type        = string
  default     = "8548a478c6a0572e46d61d24ab2ca762"
}

locals {
  gww_worker = "dolphin-labs-prod"
}

resource "cloudflare_dns_record" "gww_apex" {
  zone_id = var.gww_zone_id
  name    = "gamesworthwatching.com"
  type    = "A"
  content = "192.0.2.1"
  proxied = true
  ttl     = 1
  comment = "proxied; Worker ${local.gww_worker} route serves all; origin unreachable on purpose"
}

resource "cloudflare_dns_record" "gww_www" {
  zone_id = var.gww_zone_id
  name    = "www"
  type    = "CNAME"
  content = "gamesworthwatching.com"
  proxied = true
  ttl     = 1
  comment = "proxied; Worker ${local.gww_worker} route serves all (308 to apex); no origin"
}

resource "cloudflare_workers_route" "gww" {
  for_each = toset(["gamesworthwatching.com/*", "www.gamesworthwatching.com/*"])
  zone_id  = var.gww_zone_id
  pattern  = each.value
  script   = local.gww_worker
}

output "gamesworthwatching" {
  description = "What serves gamesworthwatching.com"
  value       = "gamesworthwatching.com -> Cloudflare Worker ${local.gww_worker} (proxied records, Workers routes)"
}

# HTTPS AND THE APEX FOR EVERYTHING, ASSETS INCLUDED (dolphin-labs#583). The Worker redirects www and plain http to
# https://gamesworthwatching.com (cf-worker.mjs), but only for what reaches it: its static assets (/_next/static/...,
# /data/*.json, images) are served before the Worker runs, so http:// and www requests for them were answered in place.
# These run at the edge ahead of the Worker and its assets. Not `run_worker_first` in wrangler.jsonc: that sends every
# asset through the Worker, which costs an invocation per file and puts the Worker's cold start (measured 2026-10-16:
# p99 785 ms for its http redirect, against 143 ms for an asset) in front of them. Both rules act on proxied
# traffic, which is all of it: both records are always proxied.
#
# CREDENTIAL: Zone Settings write and Single Redirect (Dynamic URL Redirects) write on this zone, which the provider
# token carries for cc-games.org only (AGENTS.md); its policy needs this zone added first, the same one-PUT change.
resource "cloudflare_zone_setting" "gww_always_use_https" {
  zone_id    = var.gww_zone_id
  setting_id = "always_use_https"
  value      = "on"
}

# IMAGE TRANSFORMATIONS, for the share-preview Worker (dolphin-labs#3290). The preview renderer reads a podcast's artwork
# through `fetch(url, { cf: { image: { width: 640, ... } } })` so a 3000 px cover arrives at the size a card draws
# (web/lib/og/images.ts). With this off the request returns the original, which the renderer refuses over 4 MB: the
# card is then the branded one (the Worker logs `og_picture` with outcome `too_big`, counted in Workers Logs).
#
# COST: Cloudflare Images transformations are billed per unique transformation a month: the first 5,000 are free and
# each 1,000 after cost $0.50 (the same source image at the same size is one, however often it is read). The
# renderer asks for one size of each distinct artwork once per card version, and caches the card, so a month's count
# is the number of distinct shows and episodes shared: hundreds, inside the free allowance. Zero on a month with no
# shares. Revert by setting `off`.
#
# CREDENTIAL: Zone Settings write on this zone, as for always_use_https above.
resource "cloudflare_zone_setting" "gww_image_resizing" {
  zone_id    = var.gww_zone_id
  setting_id = "image_resizing"
  value      = "on"
}

resource "cloudflare_ruleset" "gww_redirects" {
  zone_id     = var.gww_zone_id
  name        = "gamesworthwatching.com redirects"
  description = "www to the apex before the Worker and its assets (gamesworthwatching-zone.tf)"
  kind        = "zone"
  phase       = "http_request_dynamic_redirect"

  rules = [
    {
      ref         = "www_to_apex"
      description = "www.gamesworthwatching.com to https://gamesworthwatching.com, path and query kept (308, as the Worker answers)"
      expression  = "(http.host eq \"www.gamesworthwatching.com\")"
      action      = "redirect"
      action_parameters = {
        from_value = {
          status_code           = 308
          target_url            = { expression = "concat(\"https://gamesworthwatching.com\", http.request.uri.path)" }
          preserve_query_string = true
        }
      }
      enabled = true
    },
  ]
}

# The Free plan's one rate-limiting rule: per address (and data centre), 10 s window, 10 s block, on the two anonymous
# routes that read or write per request with no cache in front of a varied query: Photos' team search
# (/api/media/search, dolphin-labs-hq/dolphin-labs#1609: each distinct query reads up to about 18 game records) and the
# app-health beacon (/api/app-health, #1885: each report counts toward the alarms the app's decode errors raise). The
# busiest address on either route over 2026-11-27/28 made 10 requests in a minute (GraphQL analytics,
# httpRequestsAdaptiveGroups by address and minute), so 60 in 10 s is six times a whole busy minute packed into ten
# seconds, room for many phones behind one carrier address, and far below a script varying the query to miss the cache.
resource "cloudflare_ruleset" "gww_rate_limit" {
  zone_id     = var.gww_zone_id
  name        = "gamesworthwatching.com rate limiting"
  description = "Anonymous per-request routes (gamesworthwatching-zone.tf)"
  kind        = "zone"
  phase       = "http_ratelimit"

  rules = [
    {
      ref         = "anonymous_routes_per_address"
      description = "/api/media/search and /api/app-health: at most 60 requests per address in 10 s"
      expression  = "(http.request.uri.path in {\"/api/media/search\" \"/api/app-health\"})"
      action      = "block"
      ratelimit = {
        characteristics     = ["ip.src", "cf.colo.id"]
        period              = 10
        requests_per_period = 60
        mitigation_timeout  = 10
      }
      enabled = true
    },
  ]
}

# A managed challenge for one kind of automated client on the game pages (issue #1327, dolphin-labs-hq/dolphin-labs#5532).
# Since 2026-12-10 a client has fetched /game/<season>/<league>-<id> pages through exits outside the US, about 110
# requests a half hour, most taking over 4 s, so the Worker's server render times out (the dolphin-worker-error-logs
# alarm, 2026-12-12). It speaks HTTP/1.1 with no cookie and a browser's User-Agent from a different consumer ISP and
# country each time, so a per-address rate limit never sees it (and the zone's one Free-plan rate-limiting rule is
# gww_rate_limit's). GraphQL analytics for /game/* over the 23 hours to 2026-12-12 11:30 UTC: 37,309 requests, 6,421 of
# them HTTP/1.1, 5,693 of those from no known bot, mostly Brazil, Argentina, Singapore, Pakistan and other countries
# outside the US, claiming Chrome or Firefox; browsers people use speak HTTP/2 or 3 (30,888 of the rest). Search engines,
# AI crawlers and link previews are known bots (cf.client.bot) and pass. A managed challenge, not a block: a person
# behind an HTTP/1.1 proxy is asked to pass a check once and gets the cookie that skips the rule.
resource "cloudflare_ruleset" "gww_waf" {
  zone_id     = var.gww_zone_id
  name        = "gamesworthwatching.com custom rules"
  description = "Automated clients on the game pages (gamesworthwatching-zone.tf)"
  kind        = "zone"
  phase       = "http_request_firewall_custom"

  rules = [
    {
      ref         = "game_pages_http1_no_cookie"
      description = "/game/*: HTTP/1.x with no cookie from no known bot gets a managed challenge (#1327)"
      expression  = "(starts_with(http.request.uri.path, \"/game/\") and http.request.version in {\"HTTP/1.0\" \"HTTP/1.1\"} and http.cookie eq \"\" and not cf.client.bot)"
      action      = "managed_challenge"
      enabled     = true
    },
    # Second managed challenge (issue #1879, dolphin-labs-hq/dolphin-labs#13143): measured 2027-01-01/02, ~197k/202k
    # requests (97%) from mainland China came from desktop Windows Chrome hitting league pages, /privacy and /settings
    # at similar rates (~19% of production Worker CPU). Scoped to page GETs only (never /api, /_next, /data, /feeds,
    # /cdn-cgi, dotted asset paths, or known bots), and a managed challenge rather than a block so a person passes once.
    {
      ref         = "cn_windows_chrome_pages"
      description = "Page GETs from mainland China on Windows Chrome from no known bot get a managed challenge (#1879)"
      expression  = "(ip.src.country eq \"CN\" and http.user_agent contains \"Windows NT\" and http.user_agent contains \"Chrome/\" and http.request.method eq \"GET\" and not starts_with(http.request.uri.path, \"/api/\") and not starts_with(http.request.uri.path, \"/_next/\") and not starts_with(http.request.uri.path, \"/data/\") and not starts_with(http.request.uri.path, \"/feeds/\") and not starts_with(http.request.uri.path, \"/cdn-cgi/\") and not (http.request.uri.path contains \".\") and not cf.client.bot)"
      action      = "managed_challenge"
      enabled     = true
    },
  ]
}
