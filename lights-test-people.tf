# lights-test-people.tf
#
# Made-up people for Lights' TEST site (dolphin-labs-hq/dolphin-labs apps/lights), so that our agents can walk every road there as
# somebody new, through the real sign-ins: the website, the iPhone app's "Sign In with Email" and the agent server's "Continue with
# email". The owner, 2027-01-02: "No you use test accounts" and "Literally no excuses". Nobody's own account or mailbox is used.
#
# WHO. Eight addresses, lights-test+<32 random letters and digits> on dolphin-labs.dev, drawn here once. No person has one, and there is
# no whole domain and no pattern in the policy: it names these eight and admits each only by the code that Cloudflare Access mails it.
#
# WHERE THEY GET IN. Two Access applications, both staging's: the site's exact hostname (constellation-stage-smoke.tf) and the sign-in of
# its agent server (lights-mcp-stage.tf). Never cc_games_allowed, which production's applications use too, and no other application.
# scripts/test-lights-test-people.py fails if any other file names the policy. On the site they are strangers like anybody who signs in
# with Google there today (the public beta): each has an account of their own, and reaches nobody else's house.
#
# WHERE THE CODE GOES. One literal Email Routing rule hands mail for lights-test@ (and its + forms) to a Worker with a store of its own. It
# is the file of Family's test inboxes, unchanged (family-test-inbox/inbox.mjs, the readable host): it keeps only mail from two senders, each
# with DMARC passed: Access's own, and that of Lights' accounts on staging (next part). It gives a mail once, to our agents' token alone, for
# an address of the drawn form. It checks Access's token
# itself, so a hole in Access opens nothing. It logs why it dropped a message, in a word, and never an address or a code. The code inside
# is good once and for ten minutes (Cloudflare's own rule). The mail goes when it is read, and after a day at the latest.
#
# BY THEIR LIGHTS ACCOUNT. Once the agent server signs people in at Lights' accounts service (lights-accounts-stage.tf) and no longer by Access,
# its page would know none of them. So they stand on that service's list on staging (`TEST_ADDRESSES`: let in, each code really mailed and never
# shown), and get its mail here, as a person gets theirs. scripts/workers-stage-secrets.sh lights-accounts reads them from the secret below
# and gives them to that one Worker, beside Apple's relay addresses of the other test people; nobody types one. What keeps it to the test site:
#   - that list exists on staging alone: the service gives no code to anybody where it stands without STAGING, and its deploy check lets no
#     production Worker hold it (dolphin-labs services/identity);
#   - its staging mails only who is on the list, and of this domain only `lights-test+...` (dolphin-labs, `MAIL_ONLY_TO`);
#   - its role at Amazon may mail this mailbox's + forms and the simulator, and nobody else (dolphin-labs-hq/dolphin-aws). Until that role may,
#     Amazon refuses the mail and the page says that no code could be sent.
# After a person was replaced (below), or all were taken back, load that Worker again; taken back, also delete TEST_ADDRESSES from it if it
# held nobody else, since a load takes no name away.
#
# No step by hand: the address is on the apex, where Email Routing and subaddressing are on already (lights-receipts.tf).
#
# TO TAKE IT ALL BACK: terraform apply -var lights_test_people_enabled=false (and the default here, in a pull request). The addresses, the
# policy, the rule, the Worker, its store and its hostname all go.
#
# SEATS. Each of them who signs in takes one of the account's Zero Trust seats, as any person does.

variable "lights_test_people_enabled" {
  type        = bool
  default     = true
  description = "Made-up people who may sign in to Lights' staging site and its agent server, and the inbox for their codes. False: none of it exists."
}

locals {
  lights_test_people = toset(var.lights_test_people_enabled ? ["1", "2", "3", "4", "5", "6", "7", "8"] : [])
  lights_test_inbox  = toset(var.lights_test_people_enabled ? ["stage"] : [])
  lights_test_mail = {
    domain     = local.dolphin_labs_domain
    local_part = "lights-test"
    hostname   = "lights-test-inbox.${local.dolphin_labs_domain}"
    worker     = "lights-test-inbox"
    # Access's sender for one-time codes, assembled so that no address literal sits in the repository (scripts/test-people.py):
    # https://developers.cloudflare.com/cloudflare-one/integrations/identity-providers/one-time-pin/
    sender = join("@", ["noreply", "notify.cloudflare.com"])
    # That of Lights' accounts on staging: MAIL_FROM of that Worker (dolphin-labs services/identity/wrangler.jsonc). Only its role sends from there.
    accounts_sender = join("@", ["sign-in", local.lights_accounts_stage_mail.domain])
  }
  lights_test_addresses = [for person in random_password.lights_test_person : "${local.lights_test_mail.local_part}+${person.result}@${local.lights_test_mail.domain}"]
}

# One address each. A new person in place of a used one: terraform apply -replace='random_password.lights_test_person["3"]'
resource "random_password" "lights_test_person" {
  for_each = local.lights_test_people
  length   = 32
  upper    = false
  special  = false
}

# ------------------------------------------------------------------------------------------------------ who gets in
resource "cloudflare_zero_trust_access_policy" "lights_test_people" {
  for_each         = local.lights_test_inbox
  account_id       = var.cloudflare_account_id
  name             = "Lights staging: made-up test people"
  decision         = "allow"
  session_duration = "24h"
  include          = [for address in local.lights_test_addresses : { email = { email = address } }]
  # By the mailed code alone, which only the inbox below gets.
  require = [{ login_method = { id = cloudflare_zero_trust_access_identity_provider.onetimepin.id } }]

  lifecycle {
    # Taken away only after the two applications have let go of it.
    create_before_destroy = true
  }
}

# ------------------------------------------------------------------------------------------------------ their mail
resource "cloudflare_workers_kv_namespace" "lights_test_inbox" {
  for_each   = local.lights_test_inbox
  account_id = var.cloudflare_account_id
  title      = "lights-test-inbox" # a code's email, until it is read and for a day at most
}

# All of it behind Access, with our agents' token and no person's sign-in.
resource "cloudflare_zero_trust_access_application" "lights_test_inbox" {
  for_each         = local.lights_test_inbox
  account_id       = var.cloudflare_account_id
  name             = "Lights staging test inbox, for the agents"
  type             = "self_hosted"
  domain           = local.lights_test_mail.hostname
  session_duration = "15m"

  destinations = [
    { type = "public", uri = local.lights_test_mail.hostname },
  ]

  # Declared here, never left out: an application with no policy attached lets every request through.
  policies = [
    { id = cloudflare_zero_trust_access_policy.workers_stage_agents.id, precedence = 1 },
  ]
}

resource "cloudflare_workers_script" "lights_test_inbox" {
  for_each           = local.lights_test_inbox
  account_id         = var.cloudflare_account_id
  script_name        = local.lights_test_mail.worker
  main_module        = "inbox.mjs"
  content_file       = local.family_stage_test_inbox.module
  content_sha256     = filesha256(local.family_stage_test_inbox.module)
  compatibility_date = "2026-10-01"
  # As Family's: why a message was dropped, in a word, and no log of a request.
  observability = {
    enabled            = true
    head_sampling_rate = 1
    logs               = { enabled = true, head_sampling_rate = 1, invocation_logs = false, persist = true }
    traces             = { enabled = false, head_sampling_rate = 1, persist = true }
  }

  # None of the settings of the file's other ways in (GitHub's token, production's pass): it has this one host.
  bindings = concat(
    [{ name = "MAIL", type = "kv_namespace", namespace_id = cloudflare_workers_kv_namespace.lights_test_inbox[each.key].id }],
    [for name, text in {
      OPEN        = "yes"
      DOMAIN      = local.lights_test_mail.domain
      LOCAL_PART  = local.lights_test_mail.local_part
      SENDER      = join(" ", [local.lights_test_mail.sender, local.lights_test_mail.accounts_sender])
      READ_HOST   = local.lights_test_mail.hostname
      ACCESS_TEAM = "https://ejc3.cloudflareaccess.com"
      ACCESS_AUD  = cloudflare_zero_trust_access_application.lights_test_inbox[each.key].aud
    } : { name = name, type = "plain_text", text = text }],
  )
}

# workers.dev and preview URLs off: the hostname below is the Worker's only address.
resource "cloudflare_workers_script_subdomain" "lights_test_inbox" {
  for_each         = local.lights_test_inbox
  account_id       = var.cloudflare_account_id
  script_name      = cloudflare_workers_script.lights_test_inbox[each.key].script_name
  enabled          = false
  previews_enabled = false
}

resource "cloudflare_workers_custom_domain" "lights_test_inbox" {
  for_each   = local.lights_test_inbox
  account_id = var.cloudflare_account_id
  zone_id    = var.dolphin_zone_id
  hostname   = local.lights_test_mail.hostname
  service    = cloudflare_workers_script.lights_test_inbox[each.key].script_name
  # Behind its own sign-in, and with no other address, before it is routed.
  depends_on = [
    cloudflare_zero_trust_access_application.lights_test_inbox,
    cloudflare_workers_script_subdomain.lights_test_inbox,
  ]
}

resource "cloudflare_email_routing_rule" "lights_test_inbox" {
  for_each = local.lights_test_inbox
  zone_id  = var.dolphin_zone_id
  name     = "Lights staging test inbox"
  enabled  = true
  priority = 42
  matchers = [{ type = "literal", field = "to", value = "${local.lights_test_mail.local_part}@${local.lights_test_mail.domain}" }]
  actions  = [{ type = "worker", value = [cloudflare_workers_script.lights_test_inbox[each.key].script_name] }]

  # The addresses are +<detail> forms: without subaddressing the rule would not match them.
  depends_on = [cloudflare_email_routing_dns.dolphin, terraform_data.lights_receipts_subaddressing]
}

# ------------------------------------------------------------------------------------------------------ their names, for our agents
resource "aws_secretsmanager_secret" "lights_test_people" {
  for_each    = local.lights_test_inbox
  name        = "workers-stage-agents/lights-test-people"
  description = "The made-up people who may sign in to Lights' staging site and agent server (addresses), lights-test-people.tf"
  # Gone with the switch, and not weeks later.
  recovery_window_in_days = 0
  tags                    = { Name = "workers-stage-agents/lights-test-people", Managed = "terraform" }
}

resource "aws_secretsmanager_secret_policy" "lights_test_people" {
  for_each   = local.lights_test_inbox
  secret_arn = aws_secretsmanager_secret.lights_test_people[each.key].arn
  # the same readers as the token's, word for word
  policy = replace(aws_secretsmanager_secret_policy.stage_workers_agent_access.policy,
  aws_secretsmanager_secret.stage_workers_agent_access.arn, aws_secretsmanager_secret.lights_test_people[each.key].arn)
}

resource "aws_secretsmanager_secret_version" "lights_test_people" {
  for_each      = local.lights_test_inbox
  secret_id     = aws_secretsmanager_secret.lights_test_people[each.key].id
  secret_string = jsonencode({ addresses = local.lights_test_addresses })
  depends_on    = [aws_secretsmanager_secret_policy.lights_test_people]
}
