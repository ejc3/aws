# Whom the roles of a restore let in (modules/family-recovery-key and modules/family-restore-tasks). From the users themselves: a role can't name one that isn't there.
output "people" {
  value = [for who in sort(keys(local.names)) : aws_iam_user.owner[who].arn]
}

# What scripts/family-owner-sign-in-look.py compares with what is there. No key's name is in it, only its SHA-256.
output "expected" {
  value = {
    account = var.account_id
    users   = { for who, name in local.names : name => { keys = var.keys[who], count = var.how_many[who], uncertified = [for key in var.keys[who] : key if contains(var.uncertified, key)], meant = who == "everyday" && var.name != "family-stage" ? 2 : 1, policy = local.user_policy } }
    rules = {
      (var.guardrails.name)                = { target = var.guardrails.target, content = var.guardrails.content }
      (aws_organizations_policy.rule.name) = { target = var.account_id, content = local.rule }
    }
    # who takes each of the roles, and with what: the look compares it with their trust
    roles           = var.roles
    any_level_until = var.any_level_until
    mend            = { role = local.mend_role, trust = local.mend_trust, policy = local.mend_policy }
  }
}

output "organization_policies" {
  value = { (aws_organizations_policy.rule.id) = aws_organizations_policy.rule.name }
}

output "look_role" {
  value = aws_iam_role.look.arn
}
