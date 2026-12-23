output "account_id" {
  value = local.account_id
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
