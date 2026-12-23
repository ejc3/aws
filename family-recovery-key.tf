# The key that opens the copies of the keys Family's identity service holds (dolphin-labs docs/family/KEY-COPIES.md, "The recovery
# key"), from modules/family-recovery-key: the key, the restore's role with the function that approves each use, and the two
# organization rules that keep them as they are.
#
# Staging's is in Family's staging account, with its copies (family-key-copies.tf). Production's will be in the backup account.
#
# OFF until family_recovery_key_stage_enabled is true, and never off again: a key that is gone leaves copies nobody can open.
#
# ORDER for a change of anything the rules protect (the key's policy, the four roles, the function): the change is applied
# with family_recovery_key_stage_rules_on = false, and put on again by the next apply. Each way tells the owner.

variable "family_recovery_key_stage_enabled" {
  type        = bool
  default     = false
  description = "Create the key that opens the copies of Family staging's keys, and what guards it. Needs family_key_copies_stage_enabled."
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
  name           = "family-stage"
  account_id     = module.family_account.account_id
  region         = var.aws_region
  admin_role_arn = "arn:aws:iam::${module.family_account.account_id}:role/OrganizationAccountAccessRole"
  copies         = { bucket = each.value.copies.bucket, log_group = each.value.copies.log_group }
  operator = {
    role_arn      = local.family_production_appliers.pinned_role_arn
    instance_arns = concat([local.family_production_appliers.applier_instance_arn], local.family_production_appliers.break_glass_instance_arns)
  }
  rules_on   = var.family_recovery_key_stage_rules_on
  depends_on = [module.family_account, aws_organizations_organization.security]
}

output "family_recovery_key" {
  description = "What the identity service pins to seal the copies of its keys, per environment (a public key, no credentials)."
  value = {
    stage = try(module.family_recovery_key_stage["stage"].recovery_key, null)
  }
}
