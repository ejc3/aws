# The production stack takes the first (production.kms_key_arn), and the copy in the second Region both.
output "keys" {
  value = {
    primary_arn  = aws_kms_key.primary.arn
    recovery_arn = aws_kms_replica_key.replica.arn
  }
}

# family-watch.tf names these to the owner when one is changed. Every organization policy of this module is here.
output "organization_policies" {
  value = { (aws_organizations_policy.guard.id) = aws_organizations_policy.guard.name }
}
