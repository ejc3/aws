# runner-keeper.tf
#
# The home of the keepers of dolphin-labs' virtual runners (dolphin-labs#14605, its switch-on issue #14722): modules/runner-keeper,
# beside the launcher (runner-app.tf), whose runners App registers these runners too. OFF: nothing runs, nothing rings.
#
# The way back is one line: runner_keeper_enabled = false. Jobs then go to another runner by their runs-on label.
#
# COST, a month, on (Ohio, prices of 1 January 2027): about $14.
#   Two keepers on Fargate Spot, ARM, 0.25 vCPU and 0.5 GB, $0.00337 an hour each      $4.91
#   Their public IPv4 addresses, $0.005 an hour each (GitHub's broker has no IPv6)     $7.30
#   The table: a beat every 3 seconds and the other keeper's look at it                $0.66
#   Ten alarm metrics                                                                  $1.00
#   The desk's rounds, logs, the image                                                 about $0.30
#   A metric of its own costs $0.30 and is sent only while something is wrong.
#   Jobs come on top: about half a cent a month for each job a day, two thirds of it writes (8 a job) and the rest the watch's look at
#   what the last days left. So $20 is reached at about 1,100 jobs a day. Reckoned with a message of 20 KB, packed; not yet measured.
#   Spot's price moves. Both keepers on demand would be $9.50 more, which is over what was agreed without the owner ($15).
# Off: the image's storage, cents.

variable "runner_keeper_enabled" {
  description = "Run the two keepers of dolphin-labs' virtual runners, their watch and alarms (dolphin-labs#14722)"
  type        = bool
  default     = false
}

variable "runner_keeper" {
  description = "What the keepers are started with (modules/runner-keeper); read only while they are on"
  type = object({
    image          = string
    runner_version = string
    machines = list(object({
      id  = string, address = string, host_key = string, leaving = optional(bool, false)
      cpu = optional(string), on_demand = optional(bool, false), move_key = optional(string)
    }))
  })
  default = { image = "", runner_version = "", machines = [] }
}

data "archive_file" "runner_keeper_desk" {
  type        = "zip"
  output_path = "${path.module}/.terraform/runner-keeper-desk.zip"
  source {
    content  = file("${path.module}/runner-app/keeper_desk.py")
    filename = "keeper_desk.py"
  }
  source {
    content  = file("${path.module}/runner-app/app_runner.py")
    filename = "app_runner.py"
  }
}

module "runner_keeper" {
  count     = var.enable_github_runner ? 1 : 0
  source    = "./modules/runner-keeper"
  providers = { aws = aws, aws.home = aws.ohio }

  enabled       = var.runner_keeper_enabled
  keeper        = var.runner_keeper
  account_id    = data.aws_caller_identity.current.account_id
  vpc_id        = aws_vpc.ohio_runner[0].id
  subnet_ids    = aws_subnet.ohio_runner[*].id
  alarm_actions = local.runner_stall_actions
  app_secret    = { name = aws_secretsmanager_secret.github_app_runners[0].name, arn = aws_secretsmanager_secret.github_app_runners[0].arn }
  desk_env      = { for name in ["APP_INSTALLATION_REPOS", "DOLPHIN_POOL_GROUP_ID", "DOLPHIN_POOL_REPOS"] : name => local.runner_app_env[name] }
  desk_zip      = { path = data.archive_file.runner_keeper_desk.output_path, hash = data.archive_file.runner_keeper_desk.output_base64sha256 }
  image_writer = {
    provider_arn = aws_iam_openid_connect_provider.github.arn
    sub          = local.dolphin_labs_main_sub
    workflow     = "${local.dolphin_labs_ci_store_repo}/.github/workflows/runner-keeper-image.yml@refs/heads/main"
  }
}

output "runner_keeper_image" {
  description = "For dolphin-labs' runner-keeper-image.yml: where the image goes, and the role that may push it"
  value       = one(module.runner_keeper[*].image)
}

output "runner_keeper_moves" {
  description = "By machine: what it sets up so that a VM may go on from its neighbours (GITHUB-RUNNERS.md, \"Virtual runners' keepers\")"
  value       = one(module.runner_keeper[*].moves)
}

output "runner_keeper_machine" {
  description = "What a machine needs that takes the keepers' jobs (GITHUB-RUNNERS.md, \"Virtual runners' keepers\")"
  value       = one(module.runner_keeper[*].machine)
}
