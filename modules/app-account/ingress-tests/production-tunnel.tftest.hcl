mock_provider "aws" {}
mock_provider "aws" { alias = "app" }
mock_provider "cloudflare" {}

variables {
  app                  = "example-family"
  ou_name              = "Example App"
  email                = "root@example.com"
  organization_root_id = "r-example"
  region               = "us-west-1"
  global_actions       = ["iam:*"]
  appliers = {
    pinned_role_arn      = "arn:aws:iam::111122223333:role/example-admin"
    applier_instance_arn = "arn:aws:ec2:us-west-1:111122223333:instance/i-0123456789abcdef0"
  }
  stage_host = {
    hostname           = "family-sync-stage.example.com"
    access_team_domain = "https://example-team.cloudflareaccess.com"
    access_aud         = "example-audience"
  }
  stage_tunnel_token = "example-token"
}

run "staging_keeps_its_token_and_pointer_in_the_account" {
  command = plan

  assert {
    condition = (
      length(cloudflare_zero_trust_tunnel_cloudflared.production) == 0 &&
      length(aws_secretsmanager_secret.production_tunnel) == 0 &&
      !contains(keys(local.pointer), "ingress") &&
      aws_secretsmanager_secret.tunnel[0].name == "example-family/nonprod/tunnel" &&
      nonsensitive(aws_secretsmanager_secret_version.tunnel[0].secret_string) == jsonencode({ TUNNEL_TOKEN = "example-token" }) &&
      local.stage_pointer.hostname == "family-sync-stage.example.com" &&
      local.stage_pointer.access_aud == "example-audience" &&
      local.stage_pointer.access_team_domain == "https://example-team.cloudflareaccess.com" &&
      local.stage_pointer.tunnel_secret_name == "example-family/nonprod/tunnel"
    )
    error_message = "Staging retains its original secret and pointer."
  }
  # The root shows the pointer in an output, and Terraform stops every plan at one that holds something sensitive.
  assert {
    condition     = !issensitive(local.pointer) && !issensitive(local.pointer.stage) && issensitive(aws_secretsmanager_secret_version.tunnel[0].secret_string)
    error_message = "The pointer can be shown, and the token can't."
  }
}

run "dormant_production_routes_and_pointer" {
  command = plan

  variables {
    app                = "family-prod"
    stage_host         = null
    stage_tunnel_token = null
    production_tunnel = {
      cloudflare_account_id = "0123456789abcdef0123456789abcdef"
      hostname              = "family-api.example.com"
      api_port              = 8081
      api_path_regex        = "^/(family/v1/|healthz$)"
      denied_path_regex     = "^/family/(native|zero)/"
      sync_port             = 4848
    }
  }

  assert {
    condition = alltrue([
      for request in [
        { host = "family-api.example.com", path = "/healthz", service = "http://localhost:8081" },
        { host = "family-api.example.com", path = "/family/v1/native/email/start", service = "http://localhost:8081" },
        { host = "family-api.example.com", path = "/family/native/login", service = "http_status:404" },
        { host = "family-api.example.com", path = "/family/zero/query", service = "http_status:404" },
        { host = "family-api.example.com", path = "/sync/v53/connect", service = "http://localhost:4848" },
        # Only that connection reaches the sync server: any other path is refused, whoever serves it.
        { host = "family-api.example.com", path = "/", service = "http_status:404" },
        { host = "family-api.example.com", path = "/unknown", service = "http_status:404" },
        { host = "family-api.example.com", path = "/sync/v53", service = "http_status:404" },
        { host = "family-api.example.com", path = "/sync/v53/connect/unknown", service = "http_status:404" },
        { host = "family-api.example.com", path = "/unknown/sync/v53/connect", service = "http_status:404" },
        { host = "family-api.example.com", path = "/family/unknown", service = "http_status:404" },
        { host = "unrouted.example.com", path = "/healthz", service = "http_status:404" },
        ] : [
        for rule in cloudflare_zero_trust_tunnel_cloudflared_config.production[0].config.ingress : rule.service
        if(rule.hostname == null || rule.hostname == request.host) && (rule.path == null || can(regex(rule.path, request.path)))
      ][0] == request.service
    ])
    error_message = "Canonical requests must select the expected first matching API, 404, or sync rule."
  }

  assert {
    condition = (
      length(aws_secretsmanager_secret.tunnel) == 0 &&
      alltrue([
        for rule in cloudflare_zero_trust_tunnel_cloudflared_config.production[0].config.ingress :
        rule.origin_request == null
      ]) &&
      aws_secretsmanager_secret.production_tunnel[0].name == "family-prod/prod/tunnel" &&
      local.pointer.stage == null &&
      local.pointer.ingress == {
        hostname           = "family-api.example.com"
        tunnel_secret_name = "family-prod/prod/tunnel"
      }
    )
    error_message = "The dormant production connector has no stage gate and publishes only its non-secret pointer inputs."
  }
}

run "refuse_a_production_tunnel_in_the_staging_account" {
  command = plan

  variables {
    production_tunnel = {
      cloudflare_account_id = "0123456789abcdef0123456789abcdef"
      hostname              = "family-api.example.com"
      api_port              = 8081
      api_path_regex        = "^/(family/v1/|healthz$)"
      denied_path_regex     = "^/family/(native|zero)/"
      sync_port             = 4848
    }
  }

  expect_failures = [var.production_tunnel]
}

run "refuse_a_token_without_its_host" {
  command = plan
  variables { stage_host = null }
  expect_failures = [var.stage_host]
}

run "refuse_a_host_without_its_token" {
  command = plan
  variables { stage_tunnel_token = null }
  expect_failures = [var.stage_host]
}
