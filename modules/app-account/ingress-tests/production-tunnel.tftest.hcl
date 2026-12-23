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
      length(cloudflare_zero_trust_tunnel_cloudflared.production) == 0 &&
      length(aws_secretsmanager_secret.production_tunnel) == 0 &&
      !contains(keys(local.pointer), "ingress") &&
      aws_secretsmanager_secret.tunnel[0].name == "example-family/nonprod/tunnel" &&
      cloudflare_dns_record.stage[0].name == "family-sync-stage.example.com" &&
      cloudflare_zero_trust_access_application.login[0].domain == "family-sync-stage.example.com/family/native/login" &&
      cloudflare_zero_trust_tunnel_cloudflared_config.stage[0].config.ingress[0].origin_request.access.required
    )
    error_message = "Staging retains its original DNS, secret, Access sign-in path and connector check."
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
        for rule in cloudflare_zero_trust_tunnel_cloudflared_config.stage[0].config.ingress : rule.service
        if(rule.hostname == null || rule.hostname == "family-sync-stage.example.com") && (rule.path == null || can(regex(rule.path, request.path)))
      ][0] == request.service
    ])
    error_message = "The API's paths reach the API, the sync connection reaches zero-cache, and every other path is a 404."
  }
}

run "without_a_name_sync_has_no_address_of_its_own" {
  command = plan

  assert {
    condition = (
      length(cloudflare_zero_trust_tunnel_cloudflared.sync) == 0 &&
      length(cloudflare_dns_record.sync) == 0 &&
      length(cloudflare_zero_trust_access_application.sync) == 0 &&
      length(aws_secretsmanager_secret.sync_tunnel) == 0
    )
    error_message = "Only stage.sync_hostname makes the second address."
  }
}

run "syncs_own_address_reaches_zero_cache_alone" {
  command = plan

  variables {
    stage = {
      cloudflare_account_id = "0123456789abcdef0123456789abcdef"
      zone_id               = "0123456789abcdef0123456789abcdef"
      hostname              = "family-sync-stage.example.com"
      sync_hostname         = "family-live-stage.example.com"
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

  assert {
    condition = alltrue([
      for request in [
        { path = "/sync/v53/connect", service = "http://localhost:4848" },
        { path = "/", service = "http://localhost:4848" },
        { path = "/healthz", service = "http_status:404" },
        { path = "/keepalive", service = "http_status:404" },
        { path = "/statz", service = "http_status:404" },
        { path = "/sync/v53", service = "http_status:404" },
        { path = "/sync/v53/connect/unknown", service = "http_status:404" },
        { path = "/family/v1/households", service = "http_status:404" },
        { path = "/family/zero/query", service = "http_status:404" },
        { path = "/family/native/login", service = "http_status:404" },
        ] : [
        for rule in cloudflare_zero_trust_tunnel_cloudflared_config.sync[0].config.ingress : rule.service
        if(rule.hostname == null || rule.hostname == "family-live-stage.example.com") && (rule.path == null || can(regex(rule.path, request.path)))
      ][0] == request.service
    ])
    error_message = "The second address carries the sync connection and the bare address, and every other path is a 404."
  }

  # Until every client uses it, the first address stays as it is, the sync connection included.
  assert {
    condition = (
      [for rule in cloudflare_zero_trust_tunnel_cloudflared_config.stage[0].config.ingress : rule.service] ==
      ["http://localhost:8081", "http://localhost:8081", "http://localhost:4848", "http_status:404"] &&
      aws_secretsmanager_secret.tunnel[0].name == "example-family/nonprod/tunnel" &&
      aws_secretsmanager_secret.sync_tunnel[0].name == "example-family/nonprod/sync-tunnel" &&
      cloudflare_dns_record.sync[0].name == "family-live-stage.example.com" &&
      cloudflare_zero_trust_access_application.sync[0].domain == "family-live-stage.example.com" &&
      cloudflare_zero_trust_tunnel_cloudflared.sync[0].name != cloudflare_zero_trust_tunnel_cloudflared.stage[0].name
    )
    error_message = "The second address has a tunnel, a secret and an Access application of its own, and changes nothing of the first."
  }
}

run "the_two_addresses_differ" {
  command = plan

  variables {
    stage = {
      cloudflare_account_id = "0123456789abcdef0123456789abcdef"
      zone_id               = "0123456789abcdef0123456789abcdef"
      hostname              = "family-sync-stage.example.com"
      sync_hostname         = "family-sync-stage.example.com"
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

  expect_failures = [var.stage]
}

run "dormant_production_routes_and_pointer" {
  command = plan

  variables {
    app   = "family-prod"
    stage = null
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
        # A path that isn't in its plain form reaches nobody. Dots inside a name are a name's.
        { host = "family-api.example.com", path = "/family/v1/../native/login", service = "http_status:404" },
        { host = "family-api.example.com", path = "/family/v1/../zero/query", service = "http_status:404" },
        { host = "family-api.example.com", path = "/family/v1/./households", service = "http_status:404" },
        { host = "family-api.example.com", path = "/family/v1/..", service = "http_status:404" },
        { host = "family-api.example.com", path = "/family/v1/..\\zero\\query", service = "http_status:404" },
        { host = "family-api.example.com", path = "/family/v1/files/a..b.json", service = "http://localhost:8081" },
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
      length(cloudflare_dns_record.stage) == 0 &&
      length(cloudflare_zero_trust_access_application.login) == 0 &&
      length(cloudflare_zero_trust_access_application.public) == 0 &&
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

run "without_a_name_production_sync_stays_on_the_first_tunnel" {
  command = plan

  variables {
    app   = "family-prod"
    stage = null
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
    condition = (
      length(cloudflare_zero_trust_tunnel_cloudflared.production_sync) == 0 &&
      length(aws_secretsmanager_secret.production_sync_tunnel) == 0 &&
      [for rule in cloudflare_zero_trust_tunnel_cloudflared_config.production[0].config.ingress : rule.service] ==
      ["http_status:404", "http://localhost:8081", "http_status:404", "http://localhost:4848", "http_status:404"]
    )
    error_message = "Only production_tunnel.sync_hostname makes the second tunnel."
  }
}

run "production_syncs_own_tunnel_reaches_it_alone_and_the_first_no_longer_does" {
  command = plan

  variables {
    app   = "family-prod"
    stage = null
    production_tunnel = {
      cloudflare_account_id = "0123456789abcdef0123456789abcdef"
      hostname              = "family-api.example.com"
      sync_hostname         = "family-live.example.com"
      api_port              = 8081
      api_path_regex        = "^/(family/v1/|healthz$)"
      denied_path_regex     = "^/family/(native|zero)/"
      sync_port             = 4848
    }
  }

  assert {
    condition = alltrue([
      for request in [
        { host = "family-live.example.com", path = "/sync/v53/connect", service = "http://localhost:4848" },
        { host = "family-live.example.com", path = "/", service = "http://localhost:4848" },
        { host = "family-live.example.com", path = "/keepalive", service = "http_status:404" },
        { host = "family-live.example.com", path = "/statz", service = "http_status:404" },
        { host = "family-live.example.com", path = "/healthz", service = "http_status:404" },
        { host = "family-live.example.com", path = "/sync/v53", service = "http_status:404" },
        { host = "family-live.example.com", path = "/sync/v53/connect/unknown", service = "http_status:404" },
        { host = "family-live.example.com", path = "/family/v1/households", service = "http_status:404" },
        { host = "family-live.example.com", path = "/family/zero/query", service = "http_status:404" },
        { host = "family-live.example.com", path = "/family/native/login", service = "http_status:404" },
        { host = "family-api.example.com", path = "/sync/v53/connect", service = "http_status:404" },
        ] : [
        for rule in cloudflare_zero_trust_tunnel_cloudflared_config.production_sync[0].config.ingress : rule.service
        if(rule.hostname == null || rule.hostname == request.host) && (rule.path == null || can(regex(rule.path, request.path)))
      ][0] == request.service
    ])
    error_message = "Sync's tunnel carries the sync connection and the bare address of its own host, and every other request is a 404."
  }

  assert {
    condition = alltrue([
      for request in [
        { path = "/healthz", service = "http://localhost:8081" },
        { path = "/family/v1/households", service = "http://localhost:8081" },
        { path = "/family/native/login", service = "http_status:404" },
        { path = "/family/zero/query", service = "http_status:404" },
        { path = "/sync/v53/connect", service = "http_status:404" },
        { path = "/family/v1/../native/login", service = "http_status:404" },
        { path = "/family/v1/../zero/query", service = "http_status:404" },
        { path = "/family/v1/./households", service = "http_status:404" },
        { path = "/family/v1/..", service = "http_status:404" },
        { path = "/family/v1/..\\zero\\query", service = "http_status:404" },
        { path = "/", service = "http_status:404" },
        ] : [
        for rule in cloudflare_zero_trust_tunnel_cloudflared_config.production[0].config.ingress : rule.service
        if(rule.hostname == null || rule.hostname == "family-api.example.com") && (rule.path == null || can(regex(rule.path, request.path)))
      ][0] == request.service
    ])
    error_message = "The first tunnel then carries the API alone."
  }

  assert {
    condition = (
      length(cloudflare_dns_record.stage) == 0 && length(cloudflare_zero_trust_access_application.public) == 0 &&
      cloudflare_zero_trust_tunnel_cloudflared.production_sync[0].name == "family-prod-sync" &&
      local.pointer.ingress == {
        hostname                = "family-api.example.com"
        tunnel_secret_name      = "family-prod/prod/tunnel"
        sync_hostname           = "family-live.example.com"
        sync_tunnel_secret_name = "family-prod/prod/sync-tunnel"
      }
    )
    error_message = "Two dormant tunnels: no public address, and the pointer names both hosts and both secrets, no value."
  }
}

run "productions_two_addresses_differ" {
  command = plan

  variables {
    app   = "family-prod"
    stage = null
    production_tunnel = {
      cloudflare_account_id = "0123456789abcdef0123456789abcdef"
      hostname              = "family-api.example.com"
      sync_hostname         = "family-api.example.com"
      api_port              = 8081
      api_path_regex        = "^/(family/v1/|healthz$)"
      denied_path_regex     = "^/family/(native|zero)/"
      sync_port             = 4848
    }
  }

  expect_failures = [var.production_tunnel]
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
