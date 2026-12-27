# family-stage-test-inbox.tf
#
# The mailbox that lets a check on staging see a real account deletion through to its end, with throwaway accounts that sign
# in as anyone does (dolphin-labs-hq/dolphin-labs#8360, a condition for production's first household:
# dolphin-labs-hq/dolphin-labs#8192). The owner agreed on 2026-12-24 to a test mailbox under $1 a month, read by one job,
# its mail gone after a day.
#
# ONE ADDRESS, check@ (and check+<detail>@) on a subdomain of its own. Cloudflare Email Routing hands its mail to a Worker
# (family-test-inbox/inbox.mjs), which keeps only Family's own sender with DMARC passed, for a day, and gives it only to
# one GitHub workflow file on dolphin-labs' `main`, which shows GitHub's own token. No secret, no AWS role, no bucket.
# Everybody else gets an empty 404. Email Routing and Workers on this account bill nothing for receiving at this size: a
# million messages are about what a month's included requests leave over, $0.30 beyond.
#
# ONE STEP BY HAND, BEFORE THE FIRST APPLY (README, "Family staging's test inbox"): enable Email Routing for the subdomain
# in Cloudflare's dashboard. NEVER as a cloudflare_email_routing_dns resource: the provider's delete takes no name and turns
# Email Routing off for the WHOLE zone, the owner's mail with it. Subaddressing is already on for the zone
# (lights-receipts.tf).
#
# The one thing in Family's staging account: the subdomain is verified there as a RECIPIENT. That account is in Amazon's
# sandbox, which mails only addresses and domains verified in it, so without this no code would leave. Nothing may send
# FROM the domain: its own policy below refuses it, and Family's task role sends from its one address only.

variable "family_stage_test_inbox_enabled" {
  type        = bool
  default     = true
  description = "Family staging's test inbox. False: the Worker keeps nothing and answers 404 to everybody, and no mail reaches it."
}

variable "family_stage_test_inbox_readable" {
  type        = bool
  default     = true
  description = "A second host, behind Access, at which our agents' token reads the rehearsal's drawn addresses (ejc3/aws#1647). False: there is no such host."
}

locals {
  family_stage_test_inbox = {
    domain      = "family-test.${local.dolphin_labs_domain}"
    local_part  = "check"
    hostname    = "family-test-inbox.${local.dolphin_labs_domain}"
    read_host   = "family-test-inbox-read.${local.dolphin_labs_domain}"
    worker      = "family-test-inbox"
    environment = "family-stage-test-inbox"
    sender      = "${local.family_email_sender.from_local_part}@${local.family_email_sender.domain}"
    module      = "${path.module}/family-test-inbox/inbox.mjs"
  }
}

resource "cloudflare_workers_kv_namespace" "family_stage_test_inbox" {
  account_id = var.cloudflare_account_id
  title      = "family-stage-test-inbox" # a code's email, for a day at most
}

resource "cloudflare_workers_script" "family_stage_test_inbox" {
  account_id         = var.cloudflare_account_id
  script_name        = local.family_stage_test_inbox.worker
  main_module        = "inbox.mjs"
  content_file       = local.family_stage_test_inbox.module
  content_sha256     = filesha256(local.family_stage_test_inbox.module)
  compatibility_date = "2026-10-01"
  # Why a message was dropped, in a word. No invocation logs: they would hold each request's address and recipient.
  # Every value Cloudflare fills in by itself is written down: without them each plan wants to clear them, and no apply does
  # (#1676). Not ignored, so that a plan still shows it when somebody switches invocation logs or traces on.
  observability = {
    enabled            = true
    head_sampling_rate = 1
    logs               = { enabled = true, head_sampling_rate = 1, invocation_logs = false, persist = true }
    traces             = { enabled = false, head_sampling_rate = 1, persist = true }
  }

  bindings = concat(
    [{ name = "MAIL", type = "kv_namespace", namespace_id = cloudflare_workers_kv_namespace.family_stage_test_inbox.id }],
    [for name, text in {
      OPEN          = var.family_stage_test_inbox_enabled ? "yes" : "no"
      DOMAIN        = local.family_stage_test_inbox.domain
      LOCAL_PART    = local.family_stage_test_inbox.local_part
      SENDER        = local.family_stage_test_inbox.sender
      AUDIENCE      = "https://${local.family_stage_test_inbox.hostname}"
      REPOSITORY    = "dolphin-labs-hq/dolphin-labs"
      REPOSITORY_ID = "1330391842"
      WORKFLOW      = ".github/workflows/family-deletion-check.yml"
      ENVIRONMENT   = local.family_stage_test_inbox.environment
      # The readable host, and whose token it takes. Without the host all three are empty, and then no request gets that far.
      READ_HOST   = var.family_stage_test_inbox_readable ? local.family_stage_test_inbox.read_host : ""
      ACCESS_TEAM = var.family_stage_test_inbox_readable ? "https://ejc3.cloudflareaccess.com" : ""
      ACCESS_AUD  = one(cloudflare_zero_trust_access_application.family_stage_test_inbox_read[*].aud) == null ? "" : cloudflare_zero_trust_access_application.family_stage_test_inbox_read[0].aud
    } : { name = name, type = "plain_text", text = text }],
  )
}

# workers.dev and preview URLs off: the hostname below is the Worker's only address.
resource "cloudflare_workers_script_subdomain" "family_stage_test_inbox" {
  account_id       = var.cloudflare_account_id
  script_name      = cloudflare_workers_script.family_stage_test_inbox.script_name
  enabled          = false
  previews_enabled = false
}

resource "cloudflare_workers_custom_domain" "family_stage_test_inbox" {
  account_id = var.cloudflare_account_id
  zone_id    = var.dolphin_zone_id
  hostname   = local.family_stage_test_inbox.hostname
  service    = cloudflare_workers_script.family_stage_test_inbox.script_name
}

# Past the *.dolphin-labs.dev sign-in gate, for this one host: a GitHub job has no session there. The Worker is the gate.
resource "cloudflare_zero_trust_access_policy" "family_stage_test_inbox_public" {
  account_id = var.cloudflare_account_id
  name       = "Family staging test inbox (the Worker checks GitHub's token)"
  decision   = "bypass"

  include = [{
    everyone = {}
  }]
}

resource "cloudflare_zero_trust_access_application" "family_stage_test_inbox_public" {
  account_id       = var.cloudflare_account_id
  name             = "Family staging test inbox"
  type             = "self_hosted"
  domain           = local.family_stage_test_inbox.hostname
  session_duration = "24h"

  destinations = [
    { type = "public", uri = local.family_stage_test_inbox.hostname },
  ]

  policies = [
    {
      id         = cloudflare_zero_trust_access_policy.family_stage_test_inbox_public.id
      precedence = 1
    },
  ]

  # Only once the name is the Worker's own: until then the *.dolphin-labs.dev record answers it, and must stay gated.
  depends_on = [cloudflare_workers_custom_domain.family_stage_test_inbox]
}

# THE READABLE HOST (ejc3/aws#1647): for a rehearsal our agents read what the identity service mailed to its drawn addresses. All of it is
# behind Access with their token alone, no person's sign-in, and the Worker checks Access's signature, audience and issuer itself. The host
# above doesn't get this way in, and this one doesn't take GitHub's.
resource "cloudflare_zero_trust_access_application" "family_stage_test_inbox_read" {
  count            = var.family_stage_test_inbox_readable ? 1 : 0
  account_id       = var.cloudflare_account_id
  name             = "Family staging test inbox, for the agents"
  type             = "self_hosted"
  domain           = local.family_stage_test_inbox.read_host
  session_duration = "24h"

  destinations = [
    { type = "public", uri = local.family_stage_test_inbox.read_host },
  ]

  policies = [
    { id = cloudflare_zero_trust_access_policy.workers_stage_agents.id, precedence = 1 },
  ]
}

resource "cloudflare_workers_custom_domain" "family_stage_test_inbox_read" {
  count      = var.family_stage_test_inbox_readable ? 1 : 0
  account_id = var.cloudflare_account_id
  zone_id    = var.dolphin_zone_id
  hostname   = local.family_stage_test_inbox.read_host
  service    = cloudflare_workers_script.family_stage_test_inbox.script_name
  # Behind its own sign-in before it is routed.
  depends_on = [cloudflare_zero_trust_access_application.family_stage_test_inbox_read]
}

# The one address. Needs the step by hand above.
resource "cloudflare_email_routing_rule" "family_stage_test_inbox" {
  count    = var.family_stage_test_inbox_enabled ? 1 : 0
  zone_id  = var.dolphin_zone_id
  name     = "Family staging test inbox"
  enabled  = true
  priority = 40
  matchers = [{ type = "literal", field = "to", value = "${local.family_stage_test_inbox.local_part}@${local.family_stage_test_inbox.domain}" }]
  actions  = [{ type = "worker", value = [cloudflare_workers_script.family_stage_test_inbox.script_name] }]

  # The check writes to check+<detail>@: without subaddressing the rule would not match.
  depends_on = [cloudflare_email_routing_dns.dolphin, terraform_data.lights_receipts_subaddressing]
}

resource "aws_sesv2_email_identity" "family_stage_test_inbox_recipient" {
  provider       = aws.family
  email_identity = local.family_stage_test_inbox.domain
}

resource "aws_sesv2_email_identity_policy" "family_stage_test_inbox_no_sending" {
  provider       = aws.family
  email_identity = aws_sesv2_email_identity.family_stage_test_inbox_recipient.email_identity
  policy_name    = "nothing-sends-from-it"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "NothingSendsFromIt"
      Effect    = "Deny"
      Principal = { AWS = "arn:aws:iam::${module.family_account.account_id}:root" } # the whole account
      Action    = ["ses:SendEmail", "ses:SendRawEmail", "ses:SendTemplatedEmail", "ses:SendBulkTemplatedEmail"]
      Resource  = aws_sesv2_email_identity.family_stage_test_inbox_recipient.arn
      # Every From but Family's sending domain, and a send that states none. SES also asks this identity about mail sent
      # TO it, whose From is Family's sender: that must go on.
      Condition = { StringNotLike = { "ses:FromAddress" = "*@${local.family_email_sender.domain}" } }
    }]
  })
}

# count, not for_each: the three tokens are known only once the identity exists.
resource "cloudflare_dns_record" "family_stage_test_inbox_recipient_dkim" {
  count   = 3
  zone_id = var.dolphin_zone_id
  name    = "${aws_sesv2_email_identity.family_stage_test_inbox_recipient.dkim_signing_attributes[0].tokens[count.index]}._domainkey.${local.family_stage_test_inbox.domain}"
  type    = "CNAME"
  content = "${aws_sesv2_email_identity.family_stage_test_inbox_recipient.dkim_signing_attributes[0].tokens[count.index]}.dkim.amazonses.com"
  proxied = false
  ttl     = 1
  comment = "Verifies the test inbox's domain as a recipient in Family staging; family-stage-test-inbox.tf"
}

# An environment of its own, for main alone: the Worker asks the token for it.
resource "github_repository_environment" "family_stage_test_inbox" {
  provider          = github.dolphin_labs_ci
  repository        = local.dolphin_labs_ci_repository
  environment       = local.family_stage_test_inbox.environment
  can_admins_bypass = true # as family-stage-github.tf: the branch policy is what holds
  deployment_branch_policy {
    protected_branches     = false
    custom_branch_policies = true
  }
}

resource "github_repository_environment_deployment_policy" "family_stage_test_inbox_main" {
  provider       = github.dolphin_labs_ci
  repository     = local.dolphin_labs_ci_repository
  environment    = github_repository_environment.family_stage_test_inbox.environment
  branch_pattern = "main"
}
