# The key that opens the copies of the keys Family's identity service holds (dolphin-labs docs/family/KEY-COPIES.md, "The recovery
# key"), from modules/family-recovery-key: the key, the restore's role, the function that writes down
# what a person approved, the one that hands the session to that run alone, and the two organization rules that keep them as they are.
#
# Staging's is in Family's staging account, with its copies (family-key-copies.tf). Production's will be in the backup account.
#
# ON for staging, its rules still off, and never off again: a key that is gone leaves copies nobody can open.
#
# ONE STEP AFTER THE OTHER (decided on 2026-12-24), each in a reviewed change of the block below. It is a local and no variable, so that nobody
# gives a value by hand that no review and no test has seen. scripts/test-family-recovery-key.py (Hold) and the plan both refuse a step too early:
# 1. enabled: only once each refusal of the two functions is proved, the one of an unknown caller included, and restores have a place to run
#    (family_recovery_key_restores). For made-up households only.
# 2. The hand-out is practised in AWS on made-up copies, with a person's approval, and each refusal is tried. That is recorded in practised, and in the
#    same change rules_on. The real key opens nothing while the rules are off: the function looks each time, right before it hands out.
# 3. Under the rules it opens a made-up copy that was sealed to it by hand. Only then may the service seal real copies, and only once one of
#    those was opened may a real household use it (family-recovery-key-ready.tf).
#
# ORDER for a change of anything the rules protect (the key's policy, the roles, the functions, their tables): three applies.
# First rules_on = false with the pull request in lifted and nothing else, then the change, then rules_on = true and lifted = null again. The
# owner is told when the rules go and when they are back.
locals {
  family_recovery_key = {
    stage = {
      enabled   = true # the owner's yes: dolphin-labs-hq/dolphin-labs#9836, question 13
      practised = null # { on = "2027-01-05", in = "#1234" }
      rules_on  = false
      # Whether a rehearsal is tried (family-rehearsal.tf, tried) at the time the rules go on. What it adds is under the rules then, and a plan that changes only one of the two is refused.
      # Never in the same change as tried: a plan can't see that, and the apply would stop half way.
      rules_with_a_rehearsal = false
      lifted                 = null # "#1234", only while the rules are off for a reviewed change
      # One copy opened by hand, while the rules are off and everybody in the key service is made up, or in an emergency: { until = "2026-12-29T20:00:00Z", in = "#1234" }
      by_hand = null
    }
    # In the backup account (family-production-restores.tf). There only the owner's own sign-in approves, once the test phase is over (family-test-phase.tf).
    prod = {
      enabled                = true # without the owner's own sign-in: family-test-phase.tf
      practised              = null
      rules_on               = false
      rules_with_a_rehearsal = false
      lifted                 = null
      by_hand                = null
    }
  }
}

# Where a restore runs, from modules/family-restore-tasks.
locals {
  family_recovery_key_restores = { stage = try(module.family_restore_stage["stage"].restores, null), prod = try(module.family_restore_prod["prod"].restores, null) }
}

resource "terraform_data" "family_recovery_key_gate" {
  for_each = { for env, key in local.family_recovery_key : env => key if key.enabled || key.rules_on || key.practised != null || key.by_hand != null }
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
      condition     = !each.value.rules_on || each.value.rules_with_a_rehearsal == contains(keys(local.family_rehearsal_tried), each.key)
      error_message = "The order is: the place for restores, the key and the rehearsal (tried) together; the practice, on made-up copies alone; then the rules, with rules_with_a_rehearsal as tried is; and only then the real key is used. While the rules are on they refuse what tried changes, in the middle of an apply. So the rehearsal comes or goes in three applies: rules off, then tried, then rules on again."
    }
    precondition {
      condition     = !each.value.rules_on || (each.value.enabled && each.value.practised != null)
      error_message = "Not before the hand-out was practised in AWS on made-up copies, and that is recorded in practised (README.md, \"Family recovery key\")."
    }
    precondition {
      condition     = !each.value.rules_on || try(local.family_restores[each.key].rules_on, false)
      error_message = "Not before the rule on who may start a restore is on (family-restore-rules.tf): without it anybody in the account could start one right after the check."
    }
    precondition {
      condition     = !each.value.rules_on || each.key == "stage" || local.family_owner_sign_in[each.key].enabled || local.family_owner_sign_in[each.key].code_mailbox
      error_message = "In production a real copy waits for a code that no program sees: either the owner's own sign-in, or code_mailbox (family-owner-sign-in.tf)."
    }
    precondition {
      condition     = each.value.by_hand == null || (each.value.enabled && !each.value.rules_on && can(regex("^20[0-9]{2}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:00Z$", each.value.by_hand.until)) && can(regex("^#[0-9]{4,}$", each.value.by_hand.in)))
      error_message = "A copy is opened by hand only while the rules are off, until a time in UTC, by a pull request that is named (README.md, \"Family recovery key\")."
    }
    precondition {
      condition     = each.value.practised == null || each.value.rules_on || each.value.lifted != null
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
  people            = local.family_owner_people.stage
  code_in_window    = local.family_owner_sign_in.stage.clean_device
  rules_on          = local.family_recovery_key.stage.rules_on
  practised         = local.family_recovery_key.stage.practised != null
  restores          = local.family_recovery_key_restores.stage
  rehearsal         = contains(keys(local.family_rehearsal_tried), each.key) ? merge(module.family_rehearsal[each.key].restored, { runner = module.family_restore_stage[each.key].rehearsal_runner }) : null
  owner_mail        = local.family_restore_mail.stage # as the restores' topic
  code_only_by_mail = local.family_owner_sign_in.stage.code_mailbox
  test_phase        = local.family_test_phase.stage
  by_hand           = local.family_recovery_key.stage.by_hand == null ? null : { until = local.family_recovery_key.stage.by_hand.until, open = local.family_opened_by_hand.stage }
  alarm_topic_arn   = one(module.family_staging_alerts[*].ingress_topic_arn)
  depends_on        = [module.family_account, aws_organizations_organization.security, terraform_data.family_recovery_key_gate]
}

module "family_recovery_key_prod" {
  for_each = { for k, v in module.family_key_copies_prod : k => v if local.family_recovery_key.prod.enabled }
  source   = "./modules/family-recovery-key"
  providers = {
    aws        = aws # the management account: the two rules
    aws.copies = aws.family_backup
  }
  name              = "family-prod"
  account_id        = module.family_backup_account.account_id
  region            = local.family_primary_region
  admin_role_arn    = "arn:aws:iam::${module.family_backup_account.account_id}:role/${local.family_production_appliers.bootstrap_role_name}"
  copies            = { bucket = each.value.copies.bucket, log_group = each.value.copies.log_group }
  operator_role_arn = local.family_production_appliers.pinned_role_arn # in the test phase; afterwards people alone
  people            = local.family_owner_people.prod
  code_in_window    = local.family_owner_sign_in.prod.clean_device
  rules_on          = local.family_recovery_key.prod.rules_on
  practised         = local.family_recovery_key.prod.practised != null
  restores          = local.family_recovery_key_restores.prod
  owner_mail        = local.family_restore_mail.prod # as the restores' topic
  code_only_by_mail = local.family_owner_sign_in.prod.code_mailbox
  test_phase        = local.family_test_phase.prod
  by_hand           = local.family_recovery_key.prod.by_hand == null ? null : { until = local.family_recovery_key.prod.by_hand.until, open = local.family_opened_by_hand.prod }
  alarm_topic_arn   = one(module.family_backup_alerts[*].ingress_topic_arn)
  depends_on        = [module.family_backup_account, aws_organizations_organization.security, terraform_data.family_recovery_key_gate]
}

output "family_recovery_key" {
  description = "What the identity service pins to seal the copies of its keys, per environment (a public key, no credentials)."
  value = {
    # with what the restores' own modules say, for scripts/family-recovery-key-check.py and -say.py
    stage = try(merge(module.family_recovery_key_stage["stage"].recovery_key, { restores = {
      rules = try(module.family_restore_rules["stage"].rules, {})
      roles = try(module.family_restore_stage["stage"].roles, {})
    } }), null)
    prod = try(merge(module.family_recovery_key_prod["prod"].recovery_key, { restores = {
      rules = try(module.family_restore_rules["prod"].rules, {})
      roles = try(module.family_restore_prod["prod"].roles, {})
    } }), null)
  }
}
