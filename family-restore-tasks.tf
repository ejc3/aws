# Where a restore of a Family environment runs (modules/family-restore-tasks; dolphin-labs docs/family/RESTORE-RUNNER.md), and the
# one workflow that may put an image there. Staging's is in Family's staging account. Production's will be in the backup account.
#
# Step 1 is ON for staging. ONE STEP AFTER THE OTHER, each a reviewed change of the block below (README.md, "Family restores: where one runs"):
# 1. enabled: the cluster, its network, the roles, the record, the repositories and the role that pushes to them. Nothing can
#    run yet, since no image is named.
# 2. image: the digest of the image built from the reviewed commit, read off that build's own page.
# 3. endpoints_until: before a run, a time in UTC at most 24 hours away. They are charged by the hour, and AWS deletes them itself at that time.
#
# While a whole restore is tried on a directory of its own (family-rehearsal.tf, tried) there is a task for that beside them, with an image of its own.
locals {
  family_restore = {
    stage = {
      enabled         = true  # the owner's yes: dolphin-labs-hq/dolphin-labs#9836, question 13
      practice_key    = false # once the recovery key's module has made alias/family-stage-recovery-practice
      image           = null  # "sha256:..."
      rehearsal_image = null  # the same, of the image built for the rehearsal
      endpoints_until = null  # "2027-01-08T20:00:00Z"
      # Once the owner's own sign-in is on: for the days of a rehearsal the administration machine may start and attach to the rehearsal's task, and to no other.
      # { from = "2027-01-20T12:00:00Z", until = "2027-01-23T00:00:00Z" }. It ends by itself, and the next plan takes the role away. What it starts gets nothing until the owner approves.
      # With the restores' rule on, family_restores (family-restore-rules.tf) is applied in the same change.
      machine_starts_a_rehearsal = null
    }
  }
}

module "family_restore_stage" {
  for_each  = { for env, r in local.family_restore : env => r if env == "stage" && r.enabled }
  source    = "./modules/family-restore-tasks"
  providers = { aws = aws.family }

  name              = "family-stage"
  account_id        = module.family_account.account_id
  region            = var.aws_region
  availability_zone = "${var.aws_region}a"
  images = { for kind, image in { keys = each.value.image, rehearsal = each.value.rehearsal_image } : kind =>
  image == null ? null : "${module.family_account.account_id}.dkr.ecr.${var.aws_region}.amazonaws.com/family-stage-restore-${kind}@${image}" }
  endpoints_until = each.value.endpoints_until
  rehearsal       = contains(keys(local.family_rehearsal_tried), each.key) ? { records_bucket = "family-stage-rehearsal-records-${module.family_account.account_id}" } : null
  starter         = each.value.machine_starts_a_rehearsal == null ? null : { principal = local.family_production_appliers.pinned_role_arn, from = each.value.machine_starts_a_rehearsal.from, until = each.value.machine_starts_a_rehearsal.until }
  # until the owner has a sign-in of their own, staging's restores are started from the administration machine
  person_principals    = local.family_owner_people[each.key] != [] ? local.family_owner_people[each.key] : [local.family_production_appliers.pinned_role_arn]
  handout_function_arn = "arn:aws:lambda:${var.aws_region}:${module.family_account.account_id}:function:family-stage-recovery-handout"
  records_bucket       = "family-stage-restore-records-${module.family_account.account_id}"
  family_account_id    = module.family_account.account_id
  alert_email          = local.family_restore_mail.stage

  depends_on = [module.family_account]
}

# The image is built and pushed by one workflow of dolphin-labs, on main, in its own environment, so that the digest the owner
# accepts is the one that build reports.
locals {
  family_restore_images = { for env, m in module.family_restore_stage : env => m.repositories.keys }
}

resource "github_repository_environment" "family_restore_image" {
  provider          = github.dolphin_labs_ci
  for_each          = local.family_restore_images
  repository        = local.dolphin_labs_ci_repository
  environment       = "family-restore-image"
  can_admins_bypass = true
  deployment_branch_policy {
    protected_branches     = false
    custom_branch_policies = true
  }
}

resource "github_repository_environment_deployment_policy" "family_restore_image_main" {
  provider       = github.dolphin_labs_ci
  for_each       = local.family_restore_images
  repository     = local.dolphin_labs_ci_repository
  environment    = github_repository_environment.family_restore_image[each.key].environment
  branch_pattern = "main"
}

resource "aws_iam_role" "family_restore_image" {
  provider             = aws.family
  for_each             = local.family_restore_images
  name                 = "family-stage-restore-image"
  description          = "dolphin-labs-hq/dolphin-labs family-restore-image.yml (main): pushes the restore task's image."
  max_session_duration = 3600
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = aws_iam_openid_connect_provider.family_github.arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud"              = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub"              = "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842:environment:family-restore-image"
          "token.actions.githubusercontent.com:ref"              = "refs/heads/main"
          "token.actions.githubusercontent.com:job_workflow_ref" = "dolphin-labs-hq/dolphin-labs/.github/workflows/family-restore-image.yml@refs/heads/main"
        }
      }
    }]
  })
}

resource "aws_iam_role_policy" "family_restore_image" {
  provider = aws.family
  for_each = local.family_restore_images
  name     = "push-one-repository" # and the rehearsal's, while there is one
  role     = aws_iam_role.family_restore_image[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "ecr:GetAuthorizationToken", Resource = "*", Condition = { StringEquals = { "aws:RequestedRegion" = var.aws_region } } },
      {
        Effect = "Allow"
        Action = [
          "ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:CompleteLayerUpload", "ecr:DescribeImages",
          "ecr:InitiateLayerUpload", "ecr:PutImage", "ecr:UploadLayerPart",
        ]
        Resource = [for kind, repository in module.family_restore_stage[each.key].repositories : repository.arn if contains(["keys", "rehearsal"], kind)]
      },
    ]
  })
}

resource "github_actions_environment_variable" "family_restore_image_role" {
  provider      = github.dolphin_labs_ci
  for_each      = local.family_restore_images
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.family_restore_image[each.key].environment
  variable_name = "FAMILY_RESTORE_IMAGE_ROLE_ARN"
  value         = aws_iam_role.family_restore_image[each.key].arn
}

# The practice key the image is built to open made-up copies with. Its ARN is not secret; the build needs it.
data "aws_kms_alias" "family_restore_practice" {
  provider = aws.family
  for_each = { for env, m in module.family_restore_stage : env => m if local.family_restore[env].practice_key }
  name     = "alias/family-stage-recovery-practice"
}

resource "github_actions_environment_variable" "family_restore_practice_key" {
  provider      = github.dolphin_labs_ci
  for_each      = data.aws_kms_alias.family_restore_practice
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.family_restore_image[each.key].environment
  variable_name = "FAMILY_RESTORE_PRACTICE_KEY_ARN"
  value         = each.value.target_key_arn
}
