# What the identity service is configured with. Names, not credentials.
output "copies" {
  value = {
    bucket           = aws_s3_bucket.copies.bucket
    region           = var.region
    role_arn         = one(aws_iam_role.copier[*].arn) # null until the service can sign in
    log_group        = local.log_group
    log_stream       = local.log_stream
    metric_namespace = local.metric_space
  }
}

# family-watch.tf names these to the owner when one is changed. Every organization policy of this module is here.
output "organization_policies" {
  value = { (aws_organizations_policy.guard.id) = aws_organizations_policy.guard.name }
}
