# Family production: the copies of the keys, the place where a restore runs, the recovery key and the owner's own sign-in for all of it, in the
# backup account, apart from the production account. The same modules as staging's, which goes through every step first.
#
# OFF. IN THIS ORDER, after steps 1 and 2 of README.md, "Family production: switching it on, in order", each with the owner's yes:
# A. ONE CHANGE: the owner's sign-in (family-owner-sign-in.tf, prod.enabled), the place, the store and the recovery key (family-recovery-key.tf, prod.enabled).
#    They name each other, so they come together. None of it needs the key service: nobody can write a copy yet. The owner passes on the mail's link, which lasts two days.
#    THE STORE AND THE KEY STAY FOR GOOD.
# B. The owner sets the password and registers the keys, and tries the three roles (family-owner-sign-in.tf, steps 2 to 4).
# C. The key service writes: issuer and subject below, once it answers with its issuer's two documents. ONLY MADE-UP PEOPLE ARE IN IT until F is done and a
#    whole restore was tried in production, and its address lets nobody else reach it.
#    Then whole, in a change of its own: what a whole restore needs in the production account. Its side here is guarded by the rules, so it comes before them.
# D. The image for practice, its digest here. The owner accepts the program and practises once on made-up copies. Nobody approves a trial or a restore yet.
# E. The rules, first the one on who may start a restore (family-restore-rules.tf), then the key's two, then the one on the owner's sign-in. Then the look back, and everything that has to be refused is tried on
#    the real key (README, step 11a).
# F. The image that knows the real key. The owner opens a copy that was begun after the rules. Then the alarms on missing copies are armed.
#    Once armed, the plan refuses to take the service's sign-in away: without it no copy is written. For a reviewed reason armed = false comes first, in a change of its own.
#
# Production's real households wait for all of it (family-recovery-key-ready.tf is staging's; production's release asks the same, in dolphin-labs).
locals {
  family_production_restores = {
    copies          = false # A. The store for the copies of the keys. For good.
    place           = false # A. The cluster, its network, the roles, the record and the store for the image
    image           = null  # D. and F. "sha256:..."
    endpoints_until = null  # before a run: "2027-01-08T20:00:00Z", 24 hours ahead at most
    whole           = false # C. What a whole restore needs in the production account: its own new locks and the wrapping key. A change of its own, after C and before the rules
    armed           = false # F. once a copy was opened, and S3's first list is there
  }
  # C. The identity service's sign-in to the backup account: { issuer_url, audience, subject }, the subject the copier's own. AWS reads the issuer's two documents when it
  # makes the provider. Not decided yet, and never staging's.
  family_production_copier = null
}

# What a whole restore reaches in the production account, for the two modules there (family-key-broker.tf, family-key-locks.tf) and the one here (family-recovery-key.tf). Each side says the same, and either alone opens
# nothing. KMS wants the role to be there when its key names it, and the rules guard that role: so after A and before E.
locals {
  family_prod_whole_restore = one([for env, place in module.family_restore_prod : {
    role_arn = "arn:aws:iam::${module.family_backup_account.account_id}:role/family-prod-key-copies-restore"
    vpc      = place.restores.vpc
  } if local.family_production_restores.whole])
  family_prod_whole_serves = one([for env, broker in module.family_key_broker_prod : {
    wrapping_key = broker.broker.key_arns[0] # the first Region's: there is no way to the other from the restores' network
    lock_tables  = module.family_key_locks_prod[env].locks.table_arns
  } if local.family_production_restores.whole])
}

resource "terraform_data" "family_prod_whole_restore" {
  count = local.family_production_restores.whole ? 1 : 0
  lifecycle {
    precondition {
      condition     = local.family_production_restores.place && local.family_production_restores.copies && local.family_recovery_key.prod.enabled && length(module.family_key_broker_prod) > 0
      error_message = "After the safe with its key and place, and after production's own keys and lock tables: it names all of them."
    }
  }
}

resource "aws_iam_openid_connect_provider" "family_prod_copier" {
  provider       = aws.family_backup
  for_each       = { for env, copier in { prod = local.family_production_copier } : env => copier if copier != null }
  url            = each.value.issuer_url
  client_id_list = [each.value.audience]
  tags           = { Purpose = "family-prod-key-copies", Managed = "terraform" }
  lifecycle {
    precondition {
      condition     = local.family_production_restores.copies && each.value.issuer_url != try(local.family_key_broker_federation.stage.issuer_url, "")
      error_message = "After the store, and with an issuer of production's own."
    }
  }
}

module "family_key_copies_prod" {
  for_each = { for env, on in { prod = local.family_production_restores.copies } : env => env if on }
  source   = "./modules/family-key-copies"
  providers = {
    aws        = aws # the management account: the guard
    aws.copies = aws.family_backup
  }
  name           = "family-prod"
  account_id     = module.family_backup_account.account_id
  region         = local.family_primary_region
  admin_role_arn = "arn:aws:iam::${module.family_backup_account.account_id}:role/${local.family_production_appliers.bootstrap_role_name}"
  federation = one([for env, copier in { prod = local.family_production_copier } : {
    oidc_provider_arn = aws_iam_openid_connect_provider.family_prod_copier[env].arn
    audience          = copier.audience
    subject           = copier.subject
  } if copier != null])
  # The backup account's own way to the owner. While that is off this is null, and the module refuses the plan.
  alarm_topic_arn = one(module.family_backup_alerts[*].ingress_topic_arn)
  armed           = local.family_production_restores.armed
  depends_on      = [module.family_backup_account, aws_organizations_organization.security]
}

module "family_restore_prod" {
  for_each  = { for env, on in { prod = local.family_production_restores.place } : env => env if on }
  source    = "./modules/family-restore-tasks"
  providers = { aws = aws.family_backup }

  name              = "family-prod"
  account_id        = module.family_backup_account.account_id
  region            = local.family_primary_region
  availability_zone = "${local.family_primary_region}a"
  images = { for kind, image in { keys = local.family_production_restores.image } : kind =>
  image == null ? null : "${module.family_backup_account.account_id}.dkr.ecr.${local.family_primary_region}.amazonaws.com/family-prod-restore-${kind}@${image}" }
  endpoints_until      = local.family_production_restores.endpoints_until
  person_principals    = local.family_owner_people.prod # nobody else: the module refuses a machine here
  handout_function_arn = "arn:aws:lambda:${local.family_primary_region}:${module.family_backup_account.account_id}:function:family-prod-recovery-handout"
  records_bucket       = "family-prod-restore-records-${module.family_backup_account.account_id}"
  list_writer_role_arn = "arn:aws:iam::${module.family_prod_account.account_id}:role/family-prod-restore-list"
  erasure_table        = local.family_erasure_ledger_name
  weekly_test          = local.family_weekly_restore_enabled
  whole                = local.family_production_restores.whole
  alert_email          = local.browser_manager_owner
  depends_on           = [module.family_backup_account]
}

# GitHub's sign-in to the backup account, for the two workflows that bring a program there: this image's, and the weekly test restore's.
resource "aws_iam_openid_connect_provider" "family_backup_github" {
  provider       = aws.family_backup
  count          = local.family_production_restores.place || local.family_weekly_restore_enabled ? 1 : 0
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

# The image, as staging's (family-restore-tasks.tf): one workflow of dolphin-labs, on main, in an environment of production's own, pushes to one repository. The digest
# that the owner accepts is the one that this build reports.
locals {
  family_prod_restore_images = { for env, m in module.family_restore_prod : env => m.repositories.keys.arn }
}

resource "github_repository_environment" "family_prod_restore_image" {
  provider          = github.dolphin_labs_ci
  for_each          = local.family_prod_restore_images
  repository        = local.dolphin_labs_ci_repository
  environment       = "family-prod-restore-image"
  can_admins_bypass = true
  deployment_branch_policy {
    protected_branches     = false
    custom_branch_policies = true
  }
}

resource "github_repository_environment_deployment_policy" "family_prod_restore_image_main" {
  provider       = github.dolphin_labs_ci
  for_each       = local.family_prod_restore_images
  repository     = local.dolphin_labs_ci_repository
  environment    = github_repository_environment.family_prod_restore_image[each.key].environment
  branch_pattern = "main"
}

resource "aws_iam_role" "family_prod_restore_image" {
  provider             = aws.family_backup
  for_each             = local.family_prod_restore_images
  name                 = "family-prod-restore-image"
  description          = "dolphin-labs-hq/dolphin-labs family-restore-image.yml (main): pushes the restore task's image."
  max_session_duration = 3600
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = aws_iam_openid_connect_provider.family_backup_github[0].arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud"              = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub"              = "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842:environment:family-prod-restore-image"
          "token.actions.githubusercontent.com:ref"              = "refs/heads/main"
          "token.actions.githubusercontent.com:job_workflow_ref" = "dolphin-labs-hq/dolphin-labs/.github/workflows/family-restore-image.yml@refs/heads/main"
        }
      }
    }]
  })
}

resource "aws_iam_role_policy" "family_prod_restore_image" {
  provider = aws.family_backup
  for_each = local.family_prod_restore_images
  name     = "push-one-repository"
  role     = aws_iam_role.family_prod_restore_image[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "ecr:GetAuthorizationToken", Resource = "*", Condition = { StringEquals = { "aws:RequestedRegion" = local.family_primary_region } } },
      {
        Effect = "Allow"
        Action = [
          "ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:CompleteLayerUpload", "ecr:DescribeImages",
          "ecr:InitiateLayerUpload", "ecr:PutImage", "ecr:UploadLayerPart",
        ]
        Resource = each.value
      },
    ]
  })
}

# What the build needs to know there. None of it is secret.
resource "github_actions_environment_variable" "family_prod_restore_image" {
  provider = github.dolphin_labs_ci
  for_each = { for name, value in {
    FAMILY_RESTORE_IMAGE_ROLE_ARN   = one(values(aws_iam_role.family_prod_restore_image)[*].arn)
    FAMILY_RESTORE_PRACTICE_KEY_ARN = one([for key in module.family_recovery_key_prod : key.recovery_key.practice.arn])
  } : name => value if local.family_production_restores.place && local.family_recovery_key.prod.enabled }
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.family_prod_restore_image["prod"].environment
  variable_name = each.key
  value         = each.value == null ? "none" : each.value
  lifecycle {
    precondition {
      condition     = local.family_production_restores.copies
      error_message = "The recovery key comes with the store for the copies: without it no key is made, and nothing else would say so."
    }
  }
}
