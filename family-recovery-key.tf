# The key that opens the copies of the keys Family's identity service holds (dolphin-labs docs/family/KEY-COPIES.md, "The recovery
# key"), from modules/family-recovery-key: the key, the restore's role, the function that writes down
# what a person approved, the one that hands the session to that run alone, and the two organization rules that keep them as they are.
#
# Staging's is in Family's staging account, with its copies (family-key-copies.tf). Production's will be in the backup account.
#
# OFF, and once on, never off again: a key that is gone leaves copies nobody can open.
#
# ONE STEP AFTER THE OTHER (decided on 2026-12-24), each in a reviewed change of the block below. It is a local and no variable, so that nobody
# gives a value by hand that no review and no test has seen. scripts/test-family-recovery-key.py (Hold) and the plan both refuse a step too early:
# 1. enabled: only once each refusal of the two functions is proved, the one of an unknown caller included, and restores have a place to run
#    (family_recovery_key_restores). For made-up households only.
# 2. One copy is opened in AWS with a person's approval, and the refusals are tried. That is recorded in opened, with the key it was,
#    and in the same change rules_on. Then one copy is opened again under the rules. No real household before that.
#
# ORDER for a change of anything the rules protect (the key's policy, the roles, the functions, their tables): three applies.
# First rules_on = false with the pull request in lifted and nothing else, then the change, then rules_on = true and lifted = null again. The
# owner is told when the rules go and when they are back.
locals {
  family_recovery_key = {
    stage = {
      enabled  = false
      opened   = null # { on = "2027-01-05", in = "#1234", key = "the key's id" }
      rules_on = false
      lifted   = null # "#1234", only while the rules are off for a reviewed change
    }
  }
}

# Where a restore runs, from modules/family-restore-tasks. Not there yet.
locals {
  family_recovery_key_restores = { stage = null }
}

resource "terraform_data" "family_recovery_key_gate" {
  for_each = { for env, key in local.family_recovery_key : env => key if key.enabled || key.rules_on || key.opened != null }
  lifecycle {
    precondition {
      condition     = !strcontains(file("${path.root}/modules/family-recovery-key/approver.py"), "assume_role")
      error_message = "Not before a session goes to the approved run of a restore alone (README.md, \"Family recovery key\")."
    }
    precondition {
      condition     = !strcontains(file("${path.root}/modules/family-recovery-key/caller.py"), "not decided yet")
      error_message = "Not before the function can tell which task is asking (README.md, \"Family recovery key\")."
    }
    precondition {
      condition     = !each.value.enabled || local.family_recovery_key_restores[each.key] != null
      error_message = "Not before there is a place where a restore runs (modules/family-restore-tasks)."
    }
    precondition {
      condition     = !each.value.rules_on || (each.value.enabled && each.value.opened != null)
      error_message = "Not before one copy was opened in AWS with a person's approval, and that is recorded in opened (README.md, \"Family recovery key\")."
    }
    precondition {
      condition     = each.value.opened == null || each.value.rules_on || each.value.lifted != null
      error_message = "The two rules go off only for a reviewed change, whose pull request stands in lifted (README.md, \"Family recovery key\")."
    }
  }
}

module "family_recovery_key_stage" {
  for_each = { for k, v in module.family_key_copies_stage : k => v if local.family_recovery_key.stage.enabled }
  source   = "./modules/family-recovery-key"
  providers = {
    aws        = aws # the management account: the two rules
    aws.copies = aws.family
  }
  name              = "family-stage"
  account_id        = module.family_account.account_id
  region            = var.aws_region
  admin_role_arn    = "arn:aws:iam::${module.family_account.account_id}:role/OrganizationAccountAccessRole"
  copies            = { bucket = each.value.copies.bucket, log_group = each.value.copies.log_group }
  operator_role_arn = local.family_production_appliers.pinned_role_arn
  rules_on          = local.family_recovery_key.stage.rules_on
  opened_key        = try(local.family_recovery_key.stage.opened.key, null)
  restores          = local.family_recovery_key_restores.stage
  alarm_topic_arn   = one(module.family_staging_alerts[*].ingress_topic_arn)
  depends_on        = [module.family_account, aws_organizations_organization.security, terraform_data.family_recovery_key_gate]
}

output "family_recovery_key" {
  description = "What the identity service pins to seal the copies of its keys, per environment (a public key, no credentials)."
  value = {
    stage = try(module.family_recovery_key_stage["stage"].recovery_key, null)
  }
}
