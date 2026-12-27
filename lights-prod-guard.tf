# lights-prod-guard.tf
#
# What Lights PRODUCTION keeps in the constellation account (lights-prod-archives.tf, and production's half of
# lights-erasure.tf) is people's photos and sequences, and the job that ends a deletion. That account's administrator is the
# role constellation-terraform, which agents on two dev boxes can take (constellation-account.tf, "BOX-WIDE GRANT"). A
# bucket policy or a role there does not hold that administrator back: it can mint a key for the site's user, or change the
# job's code or role. So two organization policies on that account do, as dolphin-costume-archive.tf does for Costume
# Party. Neither can be lifted from inside the account, not even by its root user. Staging is not covered.
#
#   resource control policy   the two archives, the ledger and the job's Access token: only administration, the site's own
#                             user and the job reach the buckets, only administration and the job the token. It holds for
#                             callers from outside the account too. What each may do stays with its own IAM policy, which
#                             the next policy keeps anybody else from changing.
#   service control policy    what a resource control policy does not reach (AWS has it for S3 and Secrets Manager, not for
#                             IAM, Lambda, Scheduler or CloudWatch alarms): the site's user and its keys, the job's and the
#                             scheduler's roles, the job, its log, its schedule and its alarms. Everybody may still look at
#                             these; only administration changes them. It also keeps OrganizationAccountAccessRole, the
#                             exempted role, from being opened to somebody else, and the account from leaving the
#                             organization, which would lift both policies.
#
# Administration is OrganizationAccountAccessRole, the role this repository applies with there (provider aws.constellation),
# taken from the management account. The names are written out, not read from the resources: the policies are attached before
# anything they guard is made (the depends_on in the two files), and so must not wait for it.
#
# WHAT THIS DOES NOT STOP, for somebody who has constellation-terraform:
#   - muting the alarms where they arrive: the topic constellation-alerts is constellation's own;
#   - writing false numbers into the metrics the alarms read (any log or any PutMetricData in the account can);
#   - putting the site's user in a group whose policy denies it, which stops new second copies (the Worker then refuses the
#     upload). A group cannot give that user's key more than its own policy without the key itself.
# None of them reads a file or a key, or removes a version.
locals {
  lights_prod_guard_buckets = [
    "arn:aws:s3:::lights-gear-photos-archive-prod-${local.constellation_account_id}",
    "arn:aws:s3:::lights-own-shows-archive-prod-${local.constellation_account_id}",
    "arn:aws:s3:::lights-erasures-prod-${local.constellation_account_id}",
  ]
  lights_prod_guard_iam       = "arn:aws:iam::${local.constellation_account_id}"
  lights_prod_guard_admin     = "${local.lights_prod_guard_iam}:role/OrganizationAccountAccessRole"
  lights_prod_guard_user      = "${local.lights_prod_guard_iam}:user/lights-photos-worker-prod"
  lights_prod_guard_job       = "${local.lights_prod_guard_iam}:role/lights-erasure-prod"
  lights_prod_guard_scheduler = "${local.lights_prod_guard_iam}:role/lights-erasure-prod-scheduler"
  lights_prod_guard_here      = "${var.aws_region}:${local.constellation_account_id}"

  # AWS's own services are let through by name of what they are: they reach nothing here that a policy above does not give.
  lights_prod_guard_not_aws = { "aws:PrincipalIsAWSService" = "false" }

  lights_prod_guard_rcp = {
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "OnlyLightsReachesItsFiles"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = concat(local.lights_prod_guard_buckets, [for b in local.lights_prod_guard_buckets : "${b}/*"])
        Condition = {
          ArnNotEquals = { "aws:PrincipalArn" = [local.lights_prod_guard_admin, local.lights_prod_guard_user, local.lights_prod_guard_job] }
          BoolIfExists = local.lights_prod_guard_not_aws
        }
      },
      {
        Sid       = "OnlyTheJobReachesItsToken"
        Effect    = "Deny"
        Principal = "*"
        Action    = "secretsmanager:*"
        Resource  = "arn:aws:secretsmanager:${local.lights_prod_guard_here}:secret:lights-erasure-prod/access-*"
        Condition = {
          ArnNotEquals = { "aws:PrincipalArn" = [local.lights_prod_guard_admin, local.lights_prod_guard_job] }
          BoolIfExists = local.lights_prod_guard_not_aws
        }
      },
    ]
  }

  lights_prod_guard_scp = {
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "OnlyAdministrationChangesWhoIsWho"
        Effect    = "Deny"
        NotAction = ["iam:Get*", "iam:List*"]
        Resource  = [local.lights_prod_guard_admin, local.lights_prod_guard_user, local.lights_prod_guard_job, local.lights_prod_guard_scheduler]
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.lights_prod_guard_admin } }
      },
      {
        # The scheduler's role starts the job and the job writes its own log; their own policies give them no more.
        Sid       = "OnlyAdministrationChangesTheJob"
        Effect    = "Deny"
        NotAction = ["cloudwatch:Describe*", "cloudwatch:Get*", "cloudwatch:List*", "lambda:Get*", "lambda:List*", "logs:Describe*", "logs:Filter*", "logs:Get*", "logs:List*", "logs:StartQuery", "scheduler:Get*", "scheduler:List*"]
        Resource = [
          "arn:aws:lambda:${local.lights_prod_guard_here}:function:lights-erasure-prod",
          "arn:aws:lambda:${local.lights_prod_guard_here}:function:lights-erasure-prod:*",
          "arn:aws:scheduler:${local.lights_prod_guard_here}:schedule/default/lights-erasure-prod",
          "arn:aws:cloudwatch:${local.lights_prod_guard_here}:alarm:lights-erasure-prod-*",
          "arn:aws:logs:${local.lights_prod_guard_here}:log-group:/aws/lambda/lights-erasure-prod",
          "arn:aws:logs:${local.lights_prod_guard_here}:log-group:/aws/lambda/lights-erasure-prod:*",
        ]
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = [local.lights_prod_guard_admin, local.lights_prod_guard_job, local.lights_prod_guard_scheduler] } }
      },
      {
        Sid      = "OnlyAdministrationWiresTheJob"
        Effect   = "Deny"
        Action   = ["lambda:CreateEventSourceMapping", "lambda:UpdateEventSourceMapping"]
        Resource = "*"
        Condition = {
          ArnLike      = { "lambda:FunctionArn" = ["arn:aws:lambda:${local.lights_prod_guard_here}:function:lights-erasure-prod", "arn:aws:lambda:${local.lights_prod_guard_here}:function:lights-erasure-prod:*"] }
          ArnNotEquals = { "aws:PrincipalArn" = local.lights_prod_guard_admin }
        }
      },
      {
        Sid      = "TheAccountStaysUnderThesePolicies"
        Effect   = "Deny"
        Action   = "organizations:LeaveOrganization"
        Resource = "*"
      },
    ]
  }
}

resource "aws_organizations_policy" "lights_prod_files" {
  name        = "lights-prod-files"
  description = "Lights production's archives, deletion ledger and job token: Lights and administration only (lights-prod-guard.tf)"
  type        = "RESOURCE_CONTROL_POLICY"
  content     = jsonencode(local.lights_prod_guard_rcp)
  depends_on  = [aws_organizations_organization.security]
}

resource "aws_organizations_policy" "lights_prod_job" {
  name        = "lights-prod-job"
  description = "Lights production's deletion job, its user and its roles: only administration changes them (lights-prod-guard.tf)"
  type        = "SERVICE_CONTROL_POLICY"
  content     = jsonencode(local.lights_prod_guard_scp)
  depends_on  = [aws_organizations_organization.security]
}

# The constellation account alone: never its OU or the root.
resource "aws_organizations_policy_attachment" "lights_prod_guard" {
  for_each = {
    files = aws_organizations_policy.lights_prod_files.id
    job   = aws_organizations_policy.lights_prod_job.id
  }
  policy_id = each.value
  target_id = aws_organizations_account.constellation.id
}
