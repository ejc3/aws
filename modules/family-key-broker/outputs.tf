# What K1 configures the identity instance with. None of it is a credential.
output "broker" {
  value = {
    key_arns           = local.key_arns
    find_key_arns      = local.find_key_arns
    broker_role_arn    = aws_iam_role.broker.arn
    oidc_provider_arn  = aws_iam_openid_connect_provider.federation.arn
    issuer_url         = var.federation.issuer_url
    audience           = var.federation.audience
    subject            = var.federation.subject
    encryption_context = local.encryption_context
    guard_rule_arns    = concat(aws_cloudwatch_event_rule.guard_primary[*].arn, aws_cloudwatch_event_rule.guard_replica[*].arn)
    guard_policy_ids   = [aws_organizations_policy.identity_guard.id, aws_organizations_policy.key_guard.id]
  }
}

# The statement A6's alert topic policy needs so the delivery alarm can page (null without an alarm). EventBridge
# publishes through its own role and needs no statement.
output "alarm_topic_statement" {
  value = local.alarm_topic_statement
}

# family-watch.tf names these to the owner when one is changed. Every organization policy of this module is here.
output "organization_policies" {
  value = { for policy in [aws_organizations_policy.identity_guard, aws_organizations_policy.key_guard] : policy.id => policy.name }
}
