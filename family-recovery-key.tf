# The key that opens the copies of the keys Family's identity service holds (dolphin-labs docs/family/KEY-COPIES.md, "The recovery
# key"), from modules/family-recovery-key: the key, the restore's role with the function that approves each use, and the two
# organization rules that keep them as they are.
#
# Staging's is in Family's staging account, with its copies (family-key-copies.tf). Production's will be in the backup account.
#
# OFF until family_recovery_key_stage_enabled is true, and never off again: a key that is gone leaves copies nobody can open. It can't be true
# before the function hands a session to one approved run alone, with its refusals proved (scripts/test-family-recovery-key.py, SwitchedOn).
#
# ORDER for a change of anything the rules protect (the key's policy, the four roles, the function, the approvals' table):
# three applies. First family_recovery_key_stage_rules_on = false and nothing else, then the change, then true again. The owner
# is told when the rules go and when they are back.

variable "family_recovery_key_stage_enabled" {
  type        = bool
  default     = false
  description = "Create the key that opens the copies of Family staging's keys, and what guards it. Needs family_key_copies_stage_enabled, and an approval function that hands a session to the approved run alone."
  # Also against a value given by hand, which no test in the repository sees. The test holds the rest: that its refusals are proved.
  validation {
    condition     = !var.family_recovery_key_stage_enabled || !strcontains(file("${path.root}/modules/family-recovery-key/approver.py"), "def take(")
    error_message = "Not before a session goes to the approved run of a restore alone (README.md, \"Family recovery key\")."
  }
}

variable "family_recovery_key_stage_rules_on" {
  type        = bool
  default     = true
  description = "Whether the two organization rules on Family staging's recovery key are attached. False only while a reviewed change of what they protect is applied."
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
