# The key that opens the copies of the keys Family's identity service holds (dolphin-labs docs/family/KEY-COPIES.md, "The recovery
# key"), from modules/family-recovery-key: the key, the restore's role with the function that approves each use, and the two
# organization rules that keep them as they are.
#
# Staging's is in Family's staging account, with its copies (family-key-copies.tf). Production's will be in the backup account.
#
# OFF until family_recovery_key_stage_enabled is true, and never off again: a key that is gone leaves copies nobody can open. It can't be true
# before a second function hands a session to one approved run alone, with its refusals proved (scripts/test-family-recovery-key.py, SwitchedOn).
#
# TWO SWITCHES, ONE AFTER THE OTHER (decided on 2026-12-24). First the key with its roles and its function, the rules off, for made-up households
# only. Then one copy is opened in AWS with a person's approval, the refusals are tried, and that is recorded in family_recovery_key_stage_opened.
# Only then the rules. No real household before they are on: output family_recovery_key_ready.
#
# ORDER for a change of anything the rules protect (the key's policy, the four roles, the function, the approvals' table):
# three applies. First family_recovery_key_stage_rules_on = false and nothing else, then the change, then true again. The owner
# is told when the rules go and when they are back.

variable "family_recovery_key_stage_enabled" {
  type        = bool
  default     = false
  description = "Create the key that opens the copies of Family staging's keys, and what guards it. Needs family_key_copies_stage_enabled, and a second function that hands a session to the approved run alone."
  # Also against a value given by hand, which no test in the repository sees. The test holds the rest: that its refusals are proved.
  validation {
    condition     = !var.family_recovery_key_stage_enabled || !strcontains(file("${path.root}/modules/family-recovery-key/approver.py"), "assume_role")
    error_message = "Not before a session goes to the approved run of a restore alone (README.md, \"Family recovery key\")."
  }
}

variable "family_recovery_key_stage_opened" {
  type        = string
  default     = null
  description = "The day on which one copy was opened in AWS with a person's approval and each refusal was tried, and the pull request that has the results: \"2027-01-05 #1234\"."
  validation {
    condition     = var.family_recovery_key_stage_opened == null ? true : can(regex("^20[0-9]{2}-[0-9]{2}-[0-9]{2} #[0-9]+$", var.family_recovery_key_stage_opened))
    error_message = "The day and the pull request, as in \"2027-01-05 #1234\", or null."
  }
}

variable "family_recovery_key_stage_rules_on" {
  type        = bool
  default     = false
  description = "Whether the two organization rules on Family staging's recovery key are attached. On once a copy has been opened. After that, false only while a reviewed change of what they protect is applied."
  validation {
    condition     = !var.family_recovery_key_stage_rules_on || var.family_recovery_key_stage_opened != null
    error_message = "Not before one copy was opened in AWS with a person's approval, and that is recorded in family_recovery_key_stage_opened (README.md, \"Family recovery key\")."
  }
}

module "family_recovery_key_stage" {
  for_each = { for k, v in module.family_key_copies_stage : k => v if var.family_recovery_key_stage_enabled }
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
  rules_on          = var.family_recovery_key_stage_rules_on
  depends_on        = [module.family_account, aws_organizations_organization.security]
}

output "family_recovery_key" {
  description = "What the identity service pins to seal the copies of its keys, per environment (a public key, no credentials)."
  value = {
    stage = try(module.family_recovery_key_stage["stage"].recovery_key, null)
  }
}

output "family_recovery_key_ready" {
  description = "Whether the key may hold a real household's copies, per environment: a copy was opened, and the two rules are on. dolphin-labs lets no real household in before."
  value = {
    stage = length(module.family_recovery_key_stage) > 0 && var.family_recovery_key_stage_rules_on && var.family_recovery_key_stage_opened != null
  }
}
