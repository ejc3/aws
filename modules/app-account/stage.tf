# The app's staging host is modules/app-stage-host's (Cloudflare only). The account keeps what is in AWS: the
# connector's token and the host's values in the pointer.

locals {
  stage_on = var.stage_host != null
  stage_pointer = local.stage_on ? {
    hostname           = var.stage_host.hostname
    access_team_domain = var.stage_host.access_team_domain
    access_aud         = var.stage_host.access_aud
    site_access_aud    = var.stage_host.site_access_aud
    tunnel_secret_name = aws_secretsmanager_secret.tunnel[0].name
  } : null
}

# The connector's token, in the app's account, where its task's execution role reads it.
resource "aws_secretsmanager_secret" "tunnel" {
  count                   = local.stage_on ? 1 : 0
  provider                = aws.app
  name                    = "${var.app}/nonprod/tunnel"
  description             = "Connector token for the ${var.app}-stage Cloudflare tunnel only (ejc3/aws modules/app-account); key TUNNEL_TOKEN"
  recovery_window_in_days = 7
}
resource "aws_secretsmanager_secret_version" "tunnel" {
  count         = local.stage_on ? 1 : 0
  provider      = aws.app
  secret_id     = aws_secretsmanager_secret.tunnel[0].id
  secret_string = jsonencode({ TUNNEL_TOKEN = var.stage_host.tunnel_token })
}
