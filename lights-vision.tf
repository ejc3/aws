# lights-vision.tf
#
# Lets the Lights staging Worker (lights-stage, ejc3/constellation apps/lights-web) read a photo of a house with Claude
# Haiku 5.5: the buying wizard's photo reader (constellation docs/LIGHTS.md, "Buying hardware in the app", step 2). The
# person's photo travels in the request; nothing is stored. A Worker cannot assume an AWS role, hence a key, as
# colton-games and dolphin-maps do for moderation.
#
# Three grants:
#   invoke-claude-haiku-5-5   the shared Haiku 5.5 statements of bedrock-haiku.tf (InvokeModel and its stream on the US
#                             inference profile and the foundation model, and the first-use Marketplace subscribe for that
#                             one product). In this account, where Haiku 5.5 is already subscribed and the box roles call it.
#   invoke-claude-sonnet-5-6  the staging-only Sonnet 5.6 statements of bedrock-haiku.tf, for measuring Claude Sonnet 5.6
#                             against Haiku 5.5 on staging (#1773). LIGHTS_BEDROCK_MODEL stays on Haiku 5.5 for now;
#                             production is left on Haiku 5.5 only.
#   invoke-receipts-parser    lambda:InvokeFunctionUrl and lambda:InvokeFunction on lights-receipts-stage only, through its
#                             AWS_IAM function URL only: receipts by email (lights-receipts.tf, which holds that policy).
#
#   lights-stage   IAM user lights-vision-worker-stage; its key goes only into workers-stage/lights/terraform, which
#                  scripts/workers-stage-secrets.sh loads alongside the inventory bindings from browserbase/credentials.
#
# The container holds LIGHTS_AWS_ACCESS_KEY_ID, LIGHTS_AWS_SECRET_ACCESS_KEY, LIGHTS_BEDROCK_REGION and
# LIGHTS_BEDROCK_MODEL, the phone's sign-in settings (lights-signin.tf), the gear photos' key, region and archive
# (lights-gear-photos.tf, a user of the constellation account), and receipts by email (lights-receipts.tf): the parser's
# function URL and region, and the address's domain and local part. The 17TRACK tracking key (LIGHTS_TRACKING_API_KEY) is
# not here: scripts/workers-stage-secrets.sh lights reads the plain-string secret lights/tracking-api-key itself, so the
# value never enters Terraform state. The key is in Terraform state, as the moderation Workers' keys are.
#   Rotate: terraform apply -replace='aws_iam_access_key.lights_vision_worker', then scripts/workers-stage-secrets.sh
#   lights, after a deploy has finished.
#
# Spend: one photo of at most 1600 px is about 1,600 input tokens and 2,000 output tokens, about $0.001 at Haiku 5.5's
# list price. The Worker is behind the staging Access application (workers-stage.tf), so only the family reaches it.
# No alarm of its own: Bedrock's metrics are per model, and the boxes call Haiku 5.5 in this account too.
locals {
  lights_vision_worker = {
    user      = "lights-vision-worker-stage"
    worker    = "lights-stage"
    container = "workers-stage/lights/terraform"
  }
}

resource "aws_iam_user" "lights_vision_worker" {
  name = local.lights_vision_worker.user
  tags = { Name = local.lights_vision_worker.user, Project = "constellation-lights" }
}

resource "aws_iam_user_policy" "lights_vision_worker" {
  name   = "invoke-claude-haiku-5-5"
  user   = aws_iam_user.lights_vision_worker.name
  policy = jsonencode({ Version = "2012-10-17", Statement = local.bedrock_haiku_statements })
}

resource "aws_iam_user_policy" "lights_vision_worker_sonnet" {
  name   = "invoke-claude-sonnet-5-6"
  user   = aws_iam_user.lights_vision_worker.name
  policy = jsonencode({ Version = "2012-10-17", Statement = local.bedrock_sonnet_statements })
}

resource "aws_iam_access_key" "lights_vision_worker" {
  user = aws_iam_user.lights_vision_worker.name
}

resource "aws_secretsmanager_secret" "lights_vision_worker" {
  name                    = local.lights_vision_worker.container
  description             = "Runtime secrets of the ${local.lights_vision_worker.worker} Worker that Terraform makes (JSON: the photo reader's Bedrock key, region and model). Written by ejc3/aws lights-vision.tf; loaded by scripts/workers-stage-secrets.sh lights."
  recovery_window_in_days = 7
  tags                    = { Name = local.lights_vision_worker.container, Project = "constellation-lights" }
}

resource "aws_secretsmanager_secret_policy" "lights_vision_worker" {
  secret_arn          = aws_secretsmanager_secret.lights_vision_worker.arn
  block_public_policy = true
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue"]
      Resource  = "*"
      Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }
    }]
  })
}

resource "aws_secretsmanager_secret_version" "lights_vision_worker" {
  secret_id = aws_secretsmanager_secret.lights_vision_worker.id
  # Photos on gear (lights-gear-photos.tf) add their key, region and archive bucket; a house's own sequences
  # (lights-own-shows.tf) add their archive bucket. Deletions (lights-erasure.tf) add the ledger and its signing key.
  # The agent server (lights-mcp-stage.tf) adds its address once it has one.
  # Lights' accounts (lights-accounts-stage.tf) add the site's own key, and its token for them once their routes are open.
  secret_string = jsonencode(merge(local.lights_gear_photos_stage_secrets, local.lights_own_shows_stage_secrets, local.lights_erasure_secrets["stage"], local.lights_accounts_stage_site_key, local.lights_accounts_stage_site_secrets, local.lights_mcp_stage_site_secrets, {
    LIGHTS_AWS_ACCESS_KEY_ID     = aws_iam_access_key.lights_vision_worker.id
    LIGHTS_AWS_SECRET_ACCESS_KEY = aws_iam_access_key.lights_vision_worker.secret
    LIGHTS_BEDROCK_REGION        = local.bedrock_haiku_region
    LIGHTS_BEDROCK_MODEL         = local.bedrock_haiku_profile
    # The phone's sign-in (lights-signin.tf): the token key, and the Access team and audience whose JWT
    # /native/login checks (the lights-stage hostname application's, constellation-stage-smoke.tf).
    LIGHTS_TOKEN_KEY   = random_bytes.lights_token_key.hex
    ACCESS_TEAM_DOMAIN = local.browser_manager_issuer
    ACCESS_AUD         = cloudflare_zero_trust_access_application.lights_stage_smoke.aud
    # Sign in with Apple (constellation worker/apple.ts): the audience Apple's identity tokens name, the iPhone app's bundle
    # id (public, visible on the App Store; lights-prod.tf holds it for both Workers). Not a secret; here so the Worker has
    # one place to read it from.
    APPLE_BUNDLE_ID = local.lights_bundle_id
    # The agent token route (POST /api/v1/token): the remote MCP Worker presents this shared secret for a
    # token for the person it signed in (constellation-mcp-stage.tf holds the other side).
    LIGHTS_SERVICE_SECRET = random_password.constellation_lights_service.result
    # Receipts by email (lights-receipts.tf): the parser the Worker calls with this key (SigV4, service lambda), and
    # the address it accepts mail for, <local part>+<token>@<domain>. The address is config, not a secret; it is here
    # so the Worker has one place to read it from.
    LIGHTS_RECEIPTS_URL        = aws_lambda_function_url.lights_receipts.function_url
    LIGHTS_RECEIPTS_REGION     = var.aws_region
    LIGHTS_RECEIPTS_DOMAIN     = local.lights_receipts_domain
    LIGHTS_RECEIPTS_LOCAL_PART = local.lights_receipts_local_part
    # The operator's secret for the nightly backup and restore routes (lights-backups.tf); also in lights/admin-secret.
    LIGHTS_ADMIN_SECRET = random_password.lights_admin_secret.result
    # Whose an old sign-in is (lights-owners.tf): the records' bucket and the key, whose second copy is written first.
  }, local.lights_owners_secrets["stage"]))
  depends_on = [aws_secretsmanager_secret_version.lights_owners]

  lifecycle {
    # A staging key only in a staging container.
    precondition {
      condition     = startswith(local.lights_vision_worker.container, "workers-stage/") && endswith(local.lights_vision_worker.worker, "-stage")
      error_message = "The Lights photo reader's key must go only to a staging container (lights-vision.tf)."
    }
  }
}

output "lights_vision" {
  description = "How the Lights staging Worker reads house photos: the Bedrock region and model, and the container Terraform writes its key into."
  value = {
    region    = local.bedrock_haiku_region
    model     = local.bedrock_haiku_profile
    container = aws_secretsmanager_secret.lights_vision_worker.name
  }
}
