# family-watch.tf names this to the owner when it is changed. Every organization policy of this module is here.
output "organization_policies" {
  value = { for policy in [aws_organizations_policy.restores] : policy.id => policy.name }
}

# What scripts/family-recovery-key-say.py compares with the rule as it is.
output "rules" {
  value = { (aws_organizations_policy.restores.name) = local.rule }
}
