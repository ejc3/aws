variable "family_production_tunnel_enabled" {
  type        = bool
  default     = false
  description = "Prepare the Family production tunnel and connector secret before separate public hostname activation."
}

locals {
  family_production_api_host = "family-api.dolphin-labs.dev"
}
