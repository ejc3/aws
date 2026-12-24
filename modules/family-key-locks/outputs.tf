# What the identity service is configured with (AWS_LOCKS_ROLE_ARN, AWS_LOCKS_TABLE, AWS_LOCKS_REGIONS). Names, not
# credentials.
output "locks" {
  value = {
    role_arn   = aws_iam_role.locks.arn
    table_name = local.table_name
    regions    = "${var.regions.first},${var.regions.second}"
    table_arns = [aws_dynamodb_table.first.arn, aws_dynamodb_table.second.arn]
  }
}

# family-watch.tf names these to the owner when one is changed. Every organization policy of this module is here.
output "organization_policies" {
  value = { for policy in [aws_organizations_policy.guard, aws_organizations_policy.outsiders] : policy.id => policy.name }
}
