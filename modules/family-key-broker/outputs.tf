# What K1 configures the identity instance with. None of it is a credential.
output "broker" {
  value = {
    key_arns           = local.key_arns
    broker_role_arn    = aws_iam_role.broker.arn
    oidc_provider_arn  = aws_iam_openid_connect_provider.federation.arn
    issuer_url         = var.federation.issuer_url
    audience           = var.federation.audience
    subject            = var.federation.subject
    encryption_context = var.encryption_context
    guard_rule_arns    = concat(aws_cloudwatch_event_rule.guard_primary[*].arn, aws_cloudwatch_event_rule.guard_replica[*].arn)
  }
}
