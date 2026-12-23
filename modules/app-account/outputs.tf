output "account_id" {
  value = local.account_id
}
output "organizational_unit_id" {
  description = "The group the account is in: the organization's rules for the account are on it."
  value       = aws_organizations_organizational_unit.this.id
}
output "terraform_role_arn" {
  value = aws_iam_role.terraform.arn
}
output "pointer_name" {
  value = aws_ssm_parameter.pointer.name
}
output "pointer_arn" {
  value = aws_ssm_parameter.pointer.arn
}
output "pointer" {
  description = "What the app's repository's backend and provider name (no credentials); also in /infra/<app>"
  value       = local.pointer
}

# The ids of the production tunnels, for the DNS records that open them (family-production-public.tf). Null while there is none.
output "production_tunnels" {
  value = {
    api  = one(cloudflare_zero_trust_tunnel_cloudflared.production[*].id)
    sync = one(cloudflare_zero_trust_tunnel_cloudflared.production_sync[*].id)
  }
}

# family-watch.tf names these to the owner when one is changed. Every organization policy of this module is here.
output "organization_policies" {
  value = { for policy in concat([aws_organizations_policy.guardrails], aws_organizations_policy.recovery, aws_organizations_policy.recovery_ledger) : policy.id => policy.name }
}

# The ids of the production tunnels, for the DNS records that open them (family-production-public.tf). Null while there is none.
output "production_tunnels" {
  value = {
    api  = one(cloudflare_zero_trust_tunnel_cloudflared.production[*].id)
    sync = one(cloudflare_zero_trust_tunnel_cloudflared.production_sync[*].id)
  }
}
