mock_provider "cloudflare" {}

variables {
  app     = "example-family"
  ou_name = "Example App"
  stage = {
    cloudflare_account_id = "0123456789abcdef0123456789abcdef"
    zone_id               = "0123456789abcdef0123456789abcdef"
    hostname              = "family-sync-stage.example.com"
    team_name             = "example-team"
    access_issuer         = "https://example-team.cloudflareaccess.com"
    idp_ids               = ["example-idp"]
    api_port              = 8081
    zero_port             = 4848
    login_path            = "/family/native/login"
    api_path_regex        = "^/(family/(v1|native)/|healthz$)"
    login_policy_ids      = ["example-policy"]
  }
}

run "staging_keeps_its_existing_login_and_connector" {
  command = plan

  assert {
    condition = (
      cloudflare_dns_record.stage.name == "family-sync-stage.example.com" &&
      cloudflare_zero_trust_access_application.login.domain == "family-sync-stage.example.com/family/native/login" &&
      cloudflare_zero_trust_tunnel_cloudflared_config.stage.config.ingress[0].origin_request.access.required &&
      cloudflare_zero_trust_tunnel_cloudflared.stage.name == "example-family-stage" &&
      cloudflare_zero_trust_access_application.login.name == "Example App staging sign-in"
    )
    error_message = "Staging retains its original DNS, Access sign-in path, connector check and names."
  }
}

run "staging_routes_the_apps_paths_and_refuses_the_rest" {
  command = plan

  assert {
    condition = alltrue([
      for request in [
        { path = "/family/native/login", service = "http://localhost:8081" },
        { path = "/family/v1/households", service = "http://localhost:8081" },
        { path = "/healthz", service = "http://localhost:8081" },
        { path = "/sync/v53/connect", service = "http://localhost:4848" },
        { path = "/", service = "http_status:404" },
        { path = "/unknown", service = "http_status:404" },
        { path = "/sync/v53", service = "http_status:404" },
        { path = "/sync/v53/connect/unknown", service = "http_status:404" },
        { path = "/unknown/sync/v53/connect", service = "http_status:404" },
        { path = "/family/zero/query", service = "http_status:404" },
        ] : [
        for rule in cloudflare_zero_trust_tunnel_cloudflared_config.stage.config.ingress : rule.service
        if(rule.hostname == null || rule.hostname == "family-sync-stage.example.com") && (rule.path == null || can(regex(rule.path, request.path)))
      ][0] == request.service
    ])
    error_message = "The API's paths reach the API, the sync connection reaches zero-cache, and every other path is a 404."
  }
}

run "refuse_a_login_path_that_is_a_pattern" {
  command = plan

  variables {
    stage = merge(var.stage, { login_path = "/family/.*" })
  }

  expect_failures = [var.stage]
}
