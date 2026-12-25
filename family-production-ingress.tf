locals {
  # The owner approves connector provisioning separately from public hostname activation.
  family_production_tunnel_enabled = false
  family_production_api_host       = "family-api.dolphin-labs.dev"
  # The sync server's own address, on a tunnel of its own, as staging's family-live-stage: a release of the API then
  # interrupts nobody's live connection (dolphin-labs #8006).
  family_production_sync_host = "family-live.dolphin-labs.dev"
}
