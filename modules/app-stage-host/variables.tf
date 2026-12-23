variable "app" {
  type        = string
  description = "The app's name, as modules/app-account's: the tunnel is <app>-stage."
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,30}$", var.app))
    error_message = "app is lowercase letters, digits and hyphens."
  }
}
variable "ou_name" {
  type        = string
  description = "The app's display name in the Access applications' names, e.g. Family."
}

# The app's staging host: a remote-managed tunnel to its task, one hostname, and Access.
# On the host: login_path is behind Access (a native app's sign-in); api_path_regex goes to the API
# with no Access (the API checks its own tokens); with zero_port, the sync connection goes to zero-cache
# (sync_path_regex, sync-path.tf). Everything else is a 404: a path not named is never reachable.
variable "stage" {
  type = object({
    cloudflare_account_id = string
    zone_id               = string
    hostname              = string
    team_name             = string
    access_issuer         = string
    idp_ids               = list(string)
    api_port              = number
    zero_port             = optional(number)
    login_path            = string
    api_path_regex        = string
    # Who may sign in at login_path: existing Access policies (e.g. the family allowlist).
    login_policy_ids = list(string)
    # Audience of a separate staging site, for the app to verify at its own token exchange.
    site_access_aud = optional(string)
  })
  validation {
    # The connector's Access-required rule is this path as a regex: plain path characters only, so
    # no metacharacter can make it miss while the API's bypass rule still matches.
    condition     = can(regex("^/[A-Za-z0-9/_-]+$", var.stage.login_path))
    error_message = "stage.login_path is a plain path: /, letters, digits, _ and -."
  }
}
