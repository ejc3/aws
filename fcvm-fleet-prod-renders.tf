# fcvm-fleet-prod-renders.tf
#
# Production's two CPU host classes, as staging has them (fcvm-fleet.tf, "The renders host class" and "The Starts host
# class"), in us-east-1 and behind var.fcvm_fleet_prod_enabled like the rest of the stack:
# - the renders host, for Pages mode ("One VM per page"): one m8gd.metal-24xl while the fleet is awake, spot first, on
#   demand when spot is refused;
# - the Starts host: one c9gd.metal-48xl while a viewer watches Starts and for 120 s after the last one, spot only (the
#   GPU hosts serve the mode when spot is refused).
#
# Both boot the renders image that production's OWN pointer names, /fcvm-fleet/prod/ami-release-renders. It starts
# empty, not at staging's release, because nothing says that staging has verified that one: the publisher moves
# staging's pointer as soon as an image is built, and staging's Pages and Starts smokes come after. ejc3/fcvm's
# fleet-prod-renders-promote.yml runs both smokes against the release staging runs and then moves this pointer, through
# the prod image release function (fcvm-fleet-prod-ci.tf, publish.py ProdRendersPublisher). After its first promotion,
# local.fcvm_fleet_prod_classes turns the classes on; until then this file is the pointer and nothing else.
#
# What is shared with staging: the module, the two instance types, the first generation each group may open with
# (local.fcvm_fleet_renders_first_open_generation, local.fcvm_fleet_starts_first_generation), and the store's parts.
# Certificate, agent token, VPC, groups, templates, roles and pointer are production's own.
#
# Cost: inside the $750 a day the coordinator meters (--daily-spend-usd counts every Fleet=prod instance of these two
# Purposes) and prod's budget (fcvm-fleet-budget.tf). On demand, m8gd.metal-24xl is $5.53536 an hour, $132.85 for a day
# awake. Spot for c9gd.metal-48xl was $2.1176 to $3.2841 an hour on 2026-12-22, $78.82 at most for a day watched.

locals {
  # Which classes production runs. Both off: neither exists, whatever the pointer names. A change of their own turns
  # them on once a promotion has recorded an image, since the apply that does it restarts prod's coordinator. False
  # takes a class from the coordinator (its variables, its role's grants and the smoke's check) at the next apply; both
  # false removes the templates, groups and role too. Let the class's host end first: a coordinator without the class
  # no longer terminates one.
  fcvm_fleet_prod_classes = { pages = false, starts = false }

  # Read from the resource, whose state holds the live value after refresh, as the pair's pointer is.
  fcvm_fleet_prod_renders_release = [for p in aws_ssm_parameter.fcvm_fleet_prod_ami_renders_release : jsondecode(nonsensitive(p.value))]
  fcvm_fleet_prod_renders_amis = { for arch, image in try(local.fcvm_fleet_prod_renders_release[0].renders_amis[local.fcvm_fleet_prod_region], {}) :
  arch => image if local.fcvm_fleet_prod_classes.pages || local.fcvm_fleet_prod_classes.starts }
  # Staging's two rules (fcvm-fleet-ami-release.tf) on production's pointer: 443 opens to the renders host, and the
  # Starts host may exist, only from the generation whose image has the admission checks; and Starts needs an image
  # with the role, which the boot line without numa=off tells.
  fcvm_fleet_prod_renders_ingress_open = try(local.fcvm_fleet_prod_renders_release[0].generation >= local.fcvm_fleet_renders_first_open_generation, false)
  fcvm_fleet_prod_starts_enabled       = try(local.fcvm_fleet_prod_classes.starts && !contains(split(" ", local.fcvm_fleet_prod_renders_release[0].build.boot_params), "numa=off") && local.fcvm_fleet_prod_renders_release[0].generation >= local.fcvm_fleet_starts_first_generation, false)

  # The hosts' agent arguments: staging's (fcvm_fleet_renders_agent_args) with prod's endpoint, agent token and
  # certificate. scripts/test-fcvm-fleet.py holds the rest equal.
  fcvm_fleet_prod_renders_agent_args = var.fcvm_fleet_prod_enabled ? join(" ", [
    "--dial wss://${local.fcvm_dev_agent_prod_path}",
    "--access-secret ${aws_secretsmanager_secret.fcvm_fleet_prod_agent_access[0].name}",
    "--tls-secret ${aws_secretsmanager_secret.fcvm_fleet_prod_tls[0].name}",
    "--secret-region ${local.fcvm_fleet_home_region}",
    "--spot-notice-url http://169.254.169.254",
    "--store-ready-file /var/lib/fcvm-fleet/store-ready",
  ]) : ""

  # What the coordinator is given (FLEET_RENDERS_*, FLEET_STARTS_*) and what its role may launch: empty until the
  # class's template exists.
  fcvm_fleet_prod_renders_modules       = { for r, m in local.fcvm_fleet_prod_regional : r => m if local.fcvm_fleet_prod_classes.pages && length(m.renders_template_names) > 0 }
  fcvm_fleet_prod_starts_modules        = { for r, m in local.fcvm_fleet_prod_regional : r => m if length(m.starts_template_names) > 0 }
  fcvm_fleet_prod_renders_templates     = flatten([for r, m in local.fcvm_fleet_prod_renders_modules : [for t in m.renders_template_names : "${r}:${t}"]])
  fcvm_fleet_prod_renders_subnets       = flatten([for r, m in local.fcvm_fleet_prod_renders_modules : [for s in m.renders_subnet_ids : "${r}:${s}"]])
  fcvm_fleet_prod_starts_templates      = flatten([for r, m in local.fcvm_fleet_prod_starts_modules : [for t in m.starts_template_names : "${r}:${t}"]])
  fcvm_fleet_prod_starts_subnets        = flatten([for r, m in local.fcvm_fleet_prod_starts_modules : [for s in m.starts_subnet_ids : "${r}:${s}"]])
  fcvm_fleet_prod_renders_template_arns = flatten([for m in values(local.fcvm_fleet_prod_renders_modules) : m.renders_template_arns])
  fcvm_fleet_prod_starts_template_arns  = flatten([for m in values(local.fcvm_fleet_prod_starts_modules) : m.starts_template_arns])
  fcvm_fleet_prod_class_template_arns   = concat(local.fcvm_fleet_prod_renders_template_arns, local.fcvm_fleet_prod_starts_template_arns)
  fcvm_fleet_prod_renders_types         = distinct(flatten([for m in values(local.fcvm_fleet_prod_renders_modules) : m.renders_types]))
  fcvm_fleet_prod_starts_types          = distinct(flatten([for m in values(local.fcvm_fleet_prod_starts_modules) : m.starts_types]))
  fcvm_fleet_prod_class_purposes        = concat([for _ in keys(local.fcvm_fleet_prod_renders_modules) : "fcvm-fleet-renders"], [for _ in keys(local.fcvm_fleet_prod_starts_modules) : "fcvm-fleet-starts"])
  fcvm_fleet_prod_renders_referenced_arns = concat(
    flatten([for r, m in local.fcvm_fleet_prod_renders_modules : [for s in m.renders_subnet_ids : "arn:aws:ec2:${r}:${local.fcvm_fleet_account_id}:subnet/${s}"]]),
    flatten([for r, m in local.fcvm_fleet_prod_renders_modules : [for g in m.renders_security_group_ids : "arn:aws:ec2:${r}:${local.fcvm_fleet_account_id}:security-group/${g}"]]),
    local.fcvm_fleet_prod_renders_template_arns,
  )
  fcvm_fleet_prod_starts_referenced_arns = concat(
    flatten([for r, m in local.fcvm_fleet_prod_starts_modules : [for s in m.starts_subnet_ids : "arn:aws:ec2:${r}:${local.fcvm_fleet_account_id}:subnet/${s}"]]),
    flatten([for r, m in local.fcvm_fleet_prod_starts_modules : [for g in m.starts_security_group_ids : "arn:aws:ec2:${r}:${local.fcvm_fleet_account_id}:security-group/${g}"]]),
    local.fcvm_fleet_prod_starts_template_arns,
  )
}

# ------------------------------------------------------------------------------------------------ the image pointer
# Staging's schema (fcvm-fleet-ami-release.tf, fcvm_ami_renders_release). Empty at creation; afterwards only the prod
# image release function writes it.
resource "aws_ssm_parameter" "fcvm_fleet_prod_ami_renders_release" {
  count       = local.fcvm_fleet_prod
  provider    = aws.fcvm_fleet_east1
  name        = "${local.fcvm_prod_ami_release_parameter}-renders"
  description = "The prod fleet's renders host AMI and previous release, which staging's smokes verified; the prod promotion owns the value"
  type        = "String"
  value = jsonencode({
    version      = 1
    track        = "renders"
    generation   = 0
    source_sha   = ""
    build_id     = ""
    guard_sha256 = filesha256("${path.module}/scripts/cve-2026-98432-mitigation.py")
    renders_amis = {}
    versions     = {}
    build        = null
    previous     = null
  })
  tags = local.fcvm_fleet_prod_tags
  lifecycle {
    ignore_changes  = [value]
    prevent_destroy = true
    # As staging's: the guard digest counts once the pointer names an image, and a malformed pointer fails the plan
    # rather than reading as empty, which would plan the removal of live templates.
    postcondition {
      condition = (
        try(jsondecode(self.value).version, 0) == 1 &&
        try(jsondecode(self.value).track, "") == "renders" &&
        (try(length(jsondecode(self.value).renders_amis), 1) == 0 ||
        try(jsondecode(self.value).guard_sha256, "") == filesha256("${path.module}/scripts/cve-2026-98432-mitigation.py")) &&
        try(alltrue([for region, arches in jsondecode(self.value).renders_amis : contains(local.fcvm_fleet_regions, region) && length(arches) == 1 && contains(keys(arches), "arm64") && alltrue([
          for arch, image in arches : can(regex("^ami-[0-9a-f]{17}$", image))
        ])]), false)
      )
      error_message = "The prod Fleet renders AMI release schema or guard digest is incompatible; keep the current release and review the candidate."
    }
  }
}

# A saved plan made before a promotion would put the templates back on the image before it: refuse it.
ephemeral "aws_ssm_parameter" "fcvm_fleet_prod_ami_renders_release_guard" {
  provider        = aws.fcvm_fleet_east1
  count           = local.fcvm_fleet_prod
  arn             = aws_ssm_parameter.fcvm_fleet_prod_ami_renders_release[0].arn
  with_decryption = false
  lifecycle {
    postcondition {
      condition     = self.version == aws_ssm_parameter.fcvm_fleet_prod_ami_renders_release[0].version
      error_message = "The prod Fleet renders AMI release changed after planning; create a fresh plan."
    }
  }
}

# ------------------------------------------------------------------------------------------------ the hosts' role
# Staging's fcvm-fleet-renders for prod, used by both classes: prod's certificate and agent token, the image's store
# parts (shared, read only) and Session Manager.
resource "aws_iam_role" "fcvm_fleet_prod_renders" {
  count    = length(local.fcvm_fleet_prod_renders_amis) > 0 ? 1 : 0
  provider = aws.fcvm_fleet
  name     = "${local.fcvm_fleet_prod_stack.prefix}-renders"
  lifecycle {
    # The module hands the coordinator its templates only while its region is one of prod's coordinator host regions.
    precondition {
      condition     = contains(local.fcvm_fleet_coordinator_host_regions.prod, local.fcvm_fleet_prod_region)
      error_message = "Prod's renders and Starts hosts run in us-east-1 and need it among prod's coordinator host regions (local.fcvm_fleet_host_regions.prod)."
    }
  }
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "ec2.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
  tags = { Name = "${local.fcvm_fleet_prod_stack.prefix}-renders", Fleet = local.fcvm_fleet_prod_stack.fleet }
}

resource "aws_iam_role_policy" "fcvm_fleet_prod_renders" {
  count    = length(aws_iam_role.fcvm_fleet_prod_renders)
  provider = aws.fcvm_fleet
  name     = "fleet-renders"
  role     = aws_iam_role.fcvm_fleet_prod_renders[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ReadTheCertificateAndTheAgentToken"
        Effect   = "Allow"
        Action   = "secretsmanager:GetSecretValue"
        Resource = [aws_secretsmanager_secret.fcvm_fleet_prod_tls[0].arn, aws_secretsmanager_secret.fcvm_fleet_prod_agent_access[0].arn]
      },
      {
        Sid      = "ReadTheRendersStore"
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = "${aws_s3_bucket.fcvm_fleet_assets.arn}/factory/*/renders/store/*"
      },
    ]
  })
}

resource "aws_iam_role_policy_attachment" "fcvm_fleet_prod_renders_ssm" {
  count      = length(aws_iam_role.fcvm_fleet_prod_renders)
  provider   = aws.fcvm_fleet
  role       = aws_iam_role.fcvm_fleet_prod_renders[0].name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_instance_profile" "fcvm_fleet_prod_renders" {
  count    = length(aws_iam_role.fcvm_fleet_prod_renders)
  provider = aws.fcvm_fleet
  name     = "${local.fcvm_fleet_prod_stack.prefix}-renders"
  role     = aws_iam_role.fcvm_fleet_prod_renders[0].name
}

# ------------------------------------------------------------------------------------------------ the coordinator's grants
# Staging's fcvm-fleet-coordinator-renders for prod's templates and prod's one region, statement by statement
# (scripts/test-fcvm-fleet-starts.py decides the same requests on both). The parent CreateFleet authorization is in
# fcvm_fleet_prod_coordinator_launch, whose two fleet-wide denies admit these types and Purposes, and
# fcvm_fleet_stack_scope["prod"] adds Fleet=prod to every launch and termination. Each class's statements exist only
# with its template.
resource "aws_iam_policy" "fcvm_fleet_prod_coordinator_renders" {
  count       = length(local.fcvm_fleet_prod_class_purposes) > 0 ? 1 : 0
  provider    = aws.fcvm_fleet
  name        = "${local.fcvm_fleet_prod_coordinator}-renders"
  description = "The prod fleet coordinator launches and terminates renders and Starts hosts through their templates only"
  tags        = local.fcvm_fleet_prod_tags
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Sid       = "LaunchRendersFromTheirTemplates"
        Effect    = "Allow"
        Action    = "ec2:RunInstances"
        Resource  = local.fcvm_fleet_prod_created_arns
        Condition = { ArnLike = { "ec2:LaunchTemplate" = local.fcvm_fleet_prod_class_template_arns } }
      },
      {
        Sid      = "ValidatedRendersImagesOnly"
        Effect   = "Allow"
        Action   = ["ec2:RunInstances", "ec2:CreateFleet"]
        Resource = ["arn:aws:ec2:${local.fcvm_fleet_prod_region}::image/*"]
        Condition = {
          StringEquals = {
            "ec2:Owner"                           = local.fcvm_fleet_account_id
            "ec2:ResourceTag/Purpose"             = "fcvm-fleet"
            "ec2:ResourceTag/FleetImageKind"      = "renders"
            "ec2:ResourceTag/FleetImageValidated" = "true"
            "ec2:ResourceTag/GuardHelperSHA256"   = filesha256("${path.module}/scripts/cve-2026-98432-mitigation.py")
          }
          Bool            = { "ec2:Public" = "false" }
          ArnLikeIfExists = { "ec2:LaunchTemplate" = local.fcvm_fleet_prod_class_template_arns }
        }
      },
      {
        Sid       = "PassTheRendersRoleOnly"
        Effect    = "Allow"
        Action    = "iam:PassRole"
        Resource  = aws_iam_role.fcvm_fleet_prod_renders[*].arn
        Condition = { StringEquals = { "iam:PassedToService" = "ec2.amazonaws.com" } }
      },
      ], [for s in [
        {
          Sid       = "LaunchRendersWithTheirOwnResources"
          Effect    = "Allow"
          Action    = ["ec2:RunInstances", "ec2:CreateFleet"]
          Resource  = local.fcvm_fleet_prod_renders_referenced_arns
          Condition = { ArnLikeIfExists = { "ec2:LaunchTemplate" = local.fcvm_fleet_prod_renders_template_arns } }
        },
        {
          Sid      = "RendersTemplatesLaunchRendersTypesOnly"
          Effect   = "Deny"
          Action   = "ec2:RunInstances"
          Resource = "arn:aws:ec2:*:*:instance/*"
          Condition = {
            ArnLike         = { "ec2:LaunchTemplate" = local.fcvm_fleet_prod_renders_template_arns }
            StringNotEquals = { "ec2:InstanceType" = local.fcvm_fleet_prod_renders_types }
          }
        },
        {
          Sid      = "RendersTemplatesAreTaggedRendersOnly"
          Effect   = "Deny"
          Action   = "ec2:RunInstances"
          Resource = "arn:aws:ec2:*:*:instance/*"
          Condition = {
            ArnLike         = { "ec2:LaunchTemplate" = local.fcvm_fleet_prod_renders_template_arns }
            StringNotEquals = { "aws:RequestTag/Purpose" = "fcvm-fleet-renders" }
          }
        },
        {
          Sid       = "TerminateRendersInstancesOnly"
          Effect    = "Allow"
          Action    = "ec2:TerminateInstances"
          Resource  = "arn:aws:ec2:*:*:instance/*"
          Condition = { StringEquals = { "ec2:ResourceTag/Purpose" = "fcvm-fleet-renders", "aws:RequestedRegion" = [local.fcvm_fleet_prod_region] } }
        },
        ] : s if length(local.fcvm_fleet_prod_renders_templates) > 0], [for s in [
        {
          Sid       = "LaunchStartsWithTheirOwnResources"
          Effect    = "Allow"
          Action    = ["ec2:RunInstances", "ec2:CreateFleet"]
          Resource  = local.fcvm_fleet_prod_starts_referenced_arns
          Condition = { ArnLikeIfExists = { "ec2:LaunchTemplate" = local.fcvm_fleet_prod_starts_template_arns } }
        },
        {
          Sid      = "StartsTemplatesLaunchStartsTypesOnly"
          Effect   = "Deny"
          Action   = "ec2:RunInstances"
          Resource = "arn:aws:ec2:*:*:instance/*"
          Condition = {
            ArnLike         = { "ec2:LaunchTemplate" = local.fcvm_fleet_prod_starts_template_arns }
            StringNotEquals = { "ec2:InstanceType" = local.fcvm_fleet_prod_starts_types }
          }
        },
        {
          Sid      = "StartsTemplatesAreTaggedStartsOnly"
          Effect   = "Deny"
          Action   = "ec2:RunInstances"
          Resource = "arn:aws:ec2:*:*:instance/*"
          Condition = {
            ArnLike         = { "ec2:LaunchTemplate" = local.fcvm_fleet_prod_starts_template_arns }
            StringNotEquals = { "aws:RequestTag/Purpose" = "fcvm-fleet-starts" }
          }
        },
        {
          # Spot only, by the coordinator's own tag and by EC2's word where a request carries it (staging's comments).
          Sid      = "StartsTemplatesLaunchTaggedSpotOnly"
          Effect   = "Deny"
          Action   = "ec2:RunInstances"
          Resource = "arn:aws:ec2:*:*:instance/*"
          Condition = {
            ArnLike         = { "ec2:LaunchTemplate" = local.fcvm_fleet_prod_starts_template_arns }
            StringNotEquals = { "aws:RequestTag/Market" = "spot" }
          }
        },
        {
          Sid      = "StartsTemplatesNeverLaunchOnDemand"
          Effect   = "Deny"
          Action   = "ec2:RunInstances"
          Resource = "arn:aws:ec2:*:*:instance/*"
          Condition = {
            ArnLike      = { "ec2:LaunchTemplate" = local.fcvm_fleet_prod_starts_template_arns }
            StringEquals = { "ec2:InstanceMarketType" = "on-demand" }
          }
        },
        {
          Sid       = "TerminateStartsInstancesOnly"
          Effect    = "Allow"
          Action    = "ec2:TerminateInstances"
          Resource  = "arn:aws:ec2:*:*:instance/*"
          Condition = { StringEquals = { "ec2:ResourceTag/Purpose" = "fcvm-fleet-starts", "aws:RequestedRegion" = [local.fcvm_fleet_prod_region] } }
        },
        {
          Sid       = "ReadStartsHostConsoles"
          Effect    = "Allow"
          Action    = "ec2:GetConsoleOutput"
          Resource  = "arn:aws:ec2:*:*:instance/*"
          Condition = { StringEquals = { "ec2:ResourceTag/Purpose" = "fcvm-fleet-starts", "aws:RequestedRegion" = [local.fcvm_fleet_prod_region] } }
        },
    ] : s if length(local.fcvm_fleet_prod_starts_templates) > 0])
  })
}

resource "aws_iam_role_policy_attachment" "fcvm_fleet_prod_coordinator_renders" {
  count      = length(aws_iam_policy.fcvm_fleet_prod_coordinator_renders)
  provider   = aws.fcvm_fleet
  role       = aws_iam_role.fcvm_fleet_prod_coordinator_task[0].name
  policy_arn = aws_iam_policy.fcvm_fleet_prod_coordinator_renders[0].arn
}
