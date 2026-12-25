# family-production-test-inbox.tf
#
# Production's key service mails every code for real. Before the first household our own made-up people walk the whole way there
# (dolphin-labs-hq/dolphin-labs#10527), and somebody has to read their codes. Off: nothing of this exists until
# `family_production_test_inbox_enabled`, and it goes again when the trial is over.
#
# ONE ADDRESS, check@ (and check+<detail>@), on the subdomain at which the key service lets in our own accounts and nobody else
# (dolphin-labs services/identity, CHECKS_DOMAIN). Such an account is marked when it is made and can never share a household with
# anybody who isn't. So whoever reads these codes gets into our made-up households, and no further.
#
# A Worker and a store apart from staging's inbox (family-stage-test-inbox.tf), of the same file (family-test-inbox/inbox.mjs). It
# takes mail only from production's own sender with DMARC passed, keeps the code alone for ten minutes, and gives it once, behind
# Cloudflare Access, to a pass of its own. The pass that opens the staging sites opens nothing here, nor this one anything there.
# While production sends from staging's domain the two senders are one address: what keeps the inboxes apart is their own domains.
#
# ONE STEP BY HAND, BEFORE THE FIRST APPLY (README, "Family production's test inbox"): enable Email Routing for the subdomain.
# After step 2 of production (its mail sender), since the pass for Amazon's sandbox stands in production's account.

variable "family_production_test_inbox_enabled" {
  type        = bool
  default     = false
  description = "Family production's test inbox, for the trial with made-up people. Needs family_production_email_enabled, and Email Routing on its subdomain."

  validation {
    condition     = !var.family_production_test_inbox_enabled || var.family_production_email_enabled
    error_message = "Production's mail sender comes first: this inbox takes nobody else's mail."
  }
}

locals {
  family_production_test_inbox_count = var.family_production_test_inbox_enabled ? 1 : 0
  family_production_test_inbox = {
    domain     = "family-smoke.${local.dolphin_labs_domain}"
    local_part = "check"
    hostname   = "family-prod-test-inbox.${local.dolphin_labs_domain}"
    worker     = "family-prod-test-inbox"
    sender     = "${local.family_production_sender.from_local_part}@${local.family_production_sender.domain}"
    team       = "https://ejc3.cloudflareaccess.com"
  }
}

resource "cloudflare_workers_kv_namespace" "family_production_test_inbox" {
  count      = local.family_production_test_inbox_count
  account_id = var.cloudflare_account_id
  title      = "family-prod-test-inbox" # a code, for ten minutes at most
}

# The pass: for the trial alone. Ninety days, so that a forgotten one ends by itself.
resource "cloudflare_zero_trust_access_service_token" "family_production_test_inbox" {
  count      = local.family_production_test_inbox_count
  account_id = var.cloudflare_account_id
  name       = "family-prod-test-inbox"
  duration   = "2160h"

  lifecycle {
    create_before_destroy = true
  }
}

resource "cloudflare_zero_trust_access_policy" "family_production_test_inbox" {
  count            = local.family_production_test_inbox_count
  account_id       = var.cloudflare_account_id
  name             = "Family production test inbox: its own pass alone"
  decision         = "non_identity"
  session_duration = "15m"

  include = [{
    service_token = {
      token_id = cloudflare_zero_trust_access_service_token.family_production_test_inbox[0].id
    }
  }]
}

resource "cloudflare_zero_trust_access_application" "family_production_test_inbox" {
  count            = local.family_production_test_inbox_count
  account_id       = var.cloudflare_account_id
  name             = "Family production test inbox"
  type             = "self_hosted"
  domain           = local.family_production_test_inbox.hostname
  session_duration = "15m"

  destinations = [
    { type = "public", uri = local.family_production_test_inbox.hostname },
  ]

  # One policy, and no person's: an application with none attached lets every request through.
  policies = [
    { id = cloudflare_zero_trust_access_policy.family_production_test_inbox[0].id, precedence = 1 },
  ]
}

resource "cloudflare_workers_script" "family_production_test_inbox" {
  count              = local.family_production_test_inbox_count
  account_id         = var.cloudflare_account_id
  script_name        = local.family_production_test_inbox.worker
  main_module        = "inbox.mjs"
  content_file       = local.family_stage_test_inbox.module
  content_sha256     = filesha256(local.family_stage_test_inbox.module)
  compatibility_date = "2026-10-01"
  # As staging's: why a message was dropped, in a word, and no log of a request.
  observability = {
    enabled            = true
    head_sampling_rate = 1
    logs               = { enabled = true, head_sampling_rate = 1, invocation_logs = false, persist = true }
    traces             = { enabled = false, head_sampling_rate = 1, persist = true }
  }

  bindings = concat(
    [{ name = "MAIL", type = "kv_namespace", namespace_id = cloudflare_workers_kv_namespace.family_production_test_inbox[0].id }],
    [for name, text in {
      OPEN       = "yes"
      READER     = "access"
      DOMAIN     = local.family_production_test_inbox.domain
      LOCAL_PART = local.family_production_test_inbox.local_part
      SENDER     = local.family_production_test_inbox.sender
      TEAM       = local.family_production_test_inbox.team
      AUDIENCE   = cloudflare_zero_trust_access_application.family_production_test_inbox[0].aud
      PASS       = cloudflare_zero_trust_access_service_token.family_production_test_inbox[0].client_id
    } : { name = name, type = "plain_text", text = text }],
  )
}

# workers.dev and preview URLs off: the hostname below is the Worker's only address.
resource "cloudflare_workers_script_subdomain" "family_production_test_inbox" {
  count            = local.family_production_test_inbox_count
  account_id       = var.cloudflare_account_id
  script_name      = cloudflare_workers_script.family_production_test_inbox[0].script_name
  enabled          = false
  previews_enabled = false
}

resource "cloudflare_workers_custom_domain" "family_production_test_inbox" {
  count      = local.family_production_test_inbox_count
  account_id = var.cloudflare_account_id
  zone_id    = var.dolphin_zone_id
  hostname   = local.family_production_test_inbox.hostname
  service    = cloudflare_workers_script.family_production_test_inbox[0].script_name
  # Behind its own pass, and with no other address, before it is routed.
  depends_on = [
    cloudflare_zero_trust_access_application.family_production_test_inbox,
    cloudflare_workers_script_subdomain.family_production_test_inbox,
  ]
}

resource "cloudflare_email_routing_rule" "family_production_test_inbox" {
  count    = local.family_production_test_inbox_count
  zone_id  = var.dolphin_zone_id
  name     = "Family production test inbox"
  enabled  = true
  priority = 41
  matchers = [{ type = "literal", field = "to", value = "${local.family_production_test_inbox.local_part}@${local.family_production_test_inbox.domain}" }]
  actions  = [{ type = "worker", value = [cloudflare_workers_script.family_production_test_inbox[0].script_name] }]

  depends_on = [cloudflare_email_routing_dns.dolphin, terraform_data.lights_receipts_subaddressing]
}

# Production's account is in Amazon's sandbox at first, which mails only what is verified in it.
resource "aws_sesv2_email_identity" "family_production_test_inbox_recipient" {
  count          = local.family_production_test_inbox_count
  provider       = aws.family_prod
  email_identity = local.family_production_test_inbox.domain
}

resource "aws_sesv2_email_identity_policy" "family_production_test_inbox_no_sending" {
  count          = local.family_production_test_inbox_count
  provider       = aws.family_prod
  email_identity = aws_sesv2_email_identity.family_production_test_inbox_recipient[0].email_identity
  policy_name    = "nothing-sends-from-it"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "NothingSendsFromIt"
      Effect    = "Deny"
      Principal = { AWS = "arn:aws:iam::${module.family_prod_account.account_id}:root" } # the whole account
      Action    = ["ses:SendEmail", "ses:SendRawEmail", "ses:SendTemplatedEmail", "ses:SendBulkTemplatedEmail"]
      Resource  = aws_sesv2_email_identity.family_production_test_inbox_recipient[0].arn
      # As staging's: SES asks this identity about mail sent TO it as well, whose From is production's sender.
      Condition = { StringNotLike = { "ses:FromAddress" = "*@${local.family_production_sender.domain}" } }
    }]
  })
}

resource "cloudflare_dns_record" "family_production_test_inbox_recipient_dkim" {
  count   = 3 * local.family_production_test_inbox_count
  zone_id = var.dolphin_zone_id
  name    = "${aws_sesv2_email_identity.family_production_test_inbox_recipient[0].dkim_signing_attributes[0].tokens[count.index]}._domainkey.${local.family_production_test_inbox.domain}"
  type    = "CNAME"
  content = "${aws_sesv2_email_identity.family_production_test_inbox_recipient[0].dkim_signing_attributes[0].tokens[count.index]}.dkim.amazonses.com"
  proxied = false
  ttl     = 1
  comment = "Verifies the test inbox's domain as a recipient in Family production; family-production-test-inbox.tf"
}

resource "aws_secretsmanager_secret" "family_production_test_inbox" {
  count       = local.family_production_test_inbox_count
  name        = "workers-stage-agents/family-prod-test-inbox"
  description = "The pass (client_id, client_secret) with which our agents read the codes of the made-up people in Family production's trial"
  # Gone with the switch, and not weeks later.
  recovery_window_in_days = 0
  tags                    = { Name = "workers-stage-agents/family-prod-test-inbox", Managed = "terraform" }
}

resource "aws_secretsmanager_secret_version" "family_production_test_inbox" {
  count     = local.family_production_test_inbox_count
  secret_id = aws_secretsmanager_secret.family_production_test_inbox[0].id
  secret_string = jsonencode({
    client_id     = cloudflare_zero_trust_access_service_token.family_production_test_inbox[0].client_id
    client_secret = cloudflare_zero_trust_access_service_token.family_production_test_inbox[0].client_secret
  })
}

resource "aws_secretsmanager_secret_policy" "family_production_test_inbox" {
  count      = local.family_production_test_inbox_count
  secret_arn = aws_secretsmanager_secret.family_production_test_inbox[0].arn
  # the same readers as the staging pass's, word for word
  policy = replace(aws_secretsmanager_secret_policy.stage_workers_agent_access.policy,
  aws_secretsmanager_secret.stage_workers_agent_access.arn, aws_secretsmanager_secret.family_production_test_inbox[0].arn)
}
