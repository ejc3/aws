# Used by both tunnels: production's (production-tunnel.tf) and staging's (modules/app-stage-host, which
# links to this file).
locals {
  # All that reaches an app's zero-cache from outside, in staging and production: the connection every Zero
  # client opens, at its protocol version. The server's other paths are for its operator and its own task.
  sync_path_regex = "^/sync/v[0-9]+/connect$"
}
