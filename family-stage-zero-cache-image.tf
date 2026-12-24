# The Family task can run a specific zero-cache build from the app's own ECR mirror (family/zero-cache),
# published by its own CI workflow in dolphin-labs-hq/dolphin-labs
# (.github/workflows/family-zero-cache-image.yml; apps/family/infra/zero/image). This role lets that one
# workflow, on main, in the `family-stage` GitHub environment, push to family/zero-cache and nothing else.
# It is separate from the API deploy role (family-stage-api.tf): a job_workflow_ref pins each role to its
# own workflow file, so neither can assume the other's.
locals {
  family_zero_cache_repository = "arn:aws:ecr:${var.aws_region}:${module.family_account.account_id}:repository/family/zero-cache"
}

resource "aws_iam_role" "family_stage_zero_cache_image_ci" {
  provider = aws.family
  name     = "family-stage-zero-cache-image-ci"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "DolphinLabsFamilyZeroCacheImage"
        Effect    = "Allow"
        Principal = { Federated = aws_iam_openid_connect_provider.family_github.arn }
        Action    = "sts:AssumeRoleWithWebIdentity"
        Condition = { StringEquals = {
          "token.actions.githubusercontent.com:aud"              = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub"              = "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842:environment:family-stage"
          "token.actions.githubusercontent.com:ref"              = "refs/heads/main"
          "token.actions.githubusercontent.com:job_workflow_ref" = "dolphin-labs-hq/dolphin-labs/.github/workflows/family-zero-cache-image.yml@refs/heads/main"
        } }
      },
    ]
  })
}

resource "aws_iam_role_policy" "family_stage_zero_cache_image_ci" {
  provider = aws.family
  role     = aws_iam_role.family_stage_zero_cache_image_ci.id
  name     = "publish-family-zero-cache-image"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "ecr:GetAuthorizationToken", Resource = "*" },
      {
        Effect = "Allow"
        Action = [
          "ecr:BatchCheckLayerAvailability", "ecr:InitiateLayerUpload", "ecr:UploadLayerPart",
          "ecr:CompleteLayerUpload", "ecr:PutImage", "ecr:BatchGetImage", "ecr:DescribeImages",
        ]
        Resource = local.family_zero_cache_repository
      },
    ]
  })
}

resource "github_actions_environment_variable" "dolphin_labs_family_stage_zero_cache_image_role" {
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.dolphin_labs_family_stage_api.environment
  variable_name = "FAMILY_STAGE_ZERO_IMAGE_ROLE_ARN"
  value         = aws_iam_role.family_stage_zero_cache_image_ci.arn
}
