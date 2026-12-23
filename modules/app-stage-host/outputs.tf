# What modules/app-account needs: the token for the secret in the app's account, the rest for its pointer.
output "hostname" {
  value = var.stage.hostname
}
output "access_team_domain" {
  value = var.stage.access_issuer
}
output "access_aud" {
  description = "The sign-in application's audience tag (not a secret)."
  value       = cloudflare_zero_trust_access_application.login.aud
}
output "site_access_aud" {
  value = var.stage.site_access_aud
}
output "tunnel_token" {
  value     = data.cloudflare_zero_trust_tunnel_cloudflared_token.stage.token
  sensitive = true
}
