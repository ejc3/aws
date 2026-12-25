# Family's production website: the Worker `family-web` (dolphin-labs apps/family/web/wrangler.production.jsonc), which the
# jumpbox puts up by hand (web/scripts/production-release.sh there), and the two names it gets. Everything is off.
#
# IN THIS ORDER, each a change of one switch below, after the Worker has been put up once (a name can't point at a Worker
# that isn't there):
#   1. trial    https://family-try.dolphin-labs.dev reaches it. It lies behind the previews' sign-in (*.dolphin-labs.dev).
#   2. named    https://family.dolphin-labs.dev goes from the public-pages Worker to it (family-stage-public.tf). The login
#               stands: only /about, /privacy and /support are open, which the website serves as the same approved files.
#   3. open     the login comes off that name. THE OWNER'S, with the server's addresses (family-production-public.tf).
#               Before it: the visitor's address is signed towards the API and the key service (dolphin-labs #8192).
# BACK: open off first, then named off. Never a name with no record of its own: it would lead to the previews' tunnel.
#
# Staging's website is not touched: it is the Worker family-stage on workers.dev (workers-stage.tf), and has no name here.
#
# CREDENTIAL: a Workers custom domain needs Workers Routes write on dolphin-labs.dev for the provider token.

locals {
  family_web_production_trial = false
  family_web_production_named = false
  # The owner's go, in a change of its own.
  family_web_production_open = false

  family_web_production_worker = "family-web"
}

resource "cloudflare_workers_custom_domain" "family_web_trial" {
  count      = local.family_web_production_trial ? 1 : 0
  account_id = var.cloudflare_account_id
  zone_id    = var.dolphin_zone_id
  hostname   = "family-try.dolphin-labs.dev"
  service    = local.family_web_production_worker
}
