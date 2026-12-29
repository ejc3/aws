# dolphin-region-scp.tf
#
# Regions outside the Dolphin account's monitored three are unusable there, by policy (issue #403). dolphin-security.tf
# runs GuardDuty, Config, Security Hub and the account defaults only in local.dolphin_security_regions (us-west-1,
# us-west-2, us-east-1): all 17 regions meant 16 more provider aliases, and a plan on the 8 GB jumpbox ran out of
# memory. A service control policy on the Dolphin OU now denies every regional action anywhere else, so a credential
# that leaks from the Dolphin account (a dolphin-aws apply on nextjs-dev, a Lambda role, a person's session) cannot
# start an instance, a function or a bucket in a region nobody watches.
#
# - Attached to the Dolphin OU only. The organization root, dev-staging and this (management) account are untouched:
#   SCPs never apply to the management account, and enabling the policy type attaches AWS's FullAWSAccess to the root,
#   every OU and every account, so nothing else changes. That enabling is the one organization-wide step here.
# - Global services are exempt (NotAction): their calls carry us-east-1 or no region, and sign-in, billing and
#   Identity Center must keep working wherever the console sends them.
# - No principal is exempt, OrganizationAccountAccessRole included: an exemption by role name would be a bypass, since
#   an administrator inside the Dolphin account (dolphin-terraform) can rewrite that role's trust policy and assume it.
#   This account's Terraform touches the Dolphin account only in the three regions. Break-glass for anything found
#   elsewhere is detaching this policy from the management account, which SCPs never restrict. Service-linked roles are
#   never subject to SCPs.
# - The region list is local.dolphin_security_regions itself, so monitoring and the policy cannot drift apart.

locals {
  # Services whose actions are global (no region, or us-east-1 whatever the caller's region) and must keep working from
  # any console region. Regional services are deliberately absent: config, kms, acm, ec2 and the rest are denied
  # outside the three regions.
  dolphin_region_scp_global_actions = [
    "account:*",
    "aws-portal:*",
    "billing:*",
    "budgets:*",
    "ce:*",
    "cloudfront:*",
    "consolidatedbilling:*",
    "cur:*",
    "ec2:DescribeRegions",
    "freetier:*",
    "globalaccelerator:*",
    "health:*",
    "iam:*",
    "identitystore:*",
    "identitystore-auth:*",
    "invoicing:*",
    "notifications:*",
    "organizations:*",
    "payments:*",
    "pricing:*",
    "route53:*",
    "route53domains:*",
    "s3:GetAccountPublicAccessBlock",
    "s3:ListAllMyBuckets",
    "shield:*",
    "signin:*",
    "sso:*",
    "sso-directory:*",
    "sso-oauth:*",
    "sts:*",
    "support:*",
    "tax:*",
    "trustedadvisor:*",
    "waf:*",
  ]
  # The inference profiles whose routed requests may land outside the three regions (see DenyOutsideMonitoredRegions).
  dolphin_haiku_profile_arn = "arn:aws:bedrock:us-west-2:${aws_organizations_account.dolphin.id}:inference-profile/${local.bedrock_haiku_profile}"
  # The US Sonnet 5.5 profile, routed to the same three regions as Haiku's: dolphin-aws's x-handles role checks each
  # beat writer a monthly refresh adds with it (dolphin-labs #2073). Without it, every call routed to us-east-2 was
  # refused here (measured 2026-11-24 in CloudTrail: 16 of 16 Sonnet calls denied by this policy).
  dolphin_sonnet_profile_arn = "arn:aws:bedrock:us-west-2:${aws_organizations_account.dolphin.id}:inference-profile/us.anthropic.claude-sonnet-5-5"
  # The US Sonnet 5.6 profile, routed the same way: dolphin-aws's news pass may read each news list with it
  # (dolphin-labs #9848), and its x-handles role moves to it (dolphin-labs #9853).
  dolphin_sonnet_56_profile_arn = "arn:aws:bedrock:us-west-2:${aws_organizations_account.dolphin.id}:inference-profile/us.anthropic.claude-sonnet-5-6"
  # The US Opus 5.6 profile, routed to us-east-1, us-east-2 and us-west-2 as well (GetInferenceProfile, 2026-12-29): the
  # judge of dolphin-aws's openings job (openings.tf there, off by variable; dolphin-labs #12455), whose writer and
  # checker use the Sonnet 5.6 profile above.
  dolphin_opus_56_profile_arn = "arn:aws:bedrock:us-west-2:${aws_organizations_account.dolphin.id}:inference-profile/us.anthropic.claude-opus-5-6"
  # The US GPT-6.3 Astra profile, routed to us-east-1, us-east-2 and us-west-2 as well (its Bedrock model card,
  # 2026-12-29): dolphin-aws's openings job may call it (openings.tf there, dolphin-labs #12455).
  dolphin_astra_63_profile_arn = "arn:aws:bedrock:us-west-2:${aws_organizations_account.dolphin.id}:inference-profile/us.openai.gpt-6.3-astra"
  dolphin_region_scp = {
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "DenyOutsideMonitoredRegions"
        Effect    = "Deny"
        NotAction = local.dolphin_region_scp_global_actions
        Resource  = "*"
        Condition = {
          StringNotEquals = { "aws:RequestedRegion" = local.dolphin_security_regions }
          # Five routed exceptions: the US cross-region inference profiles for Claude Haiku 5.5, Sonnet 5.5, Sonnet 5.6,
          # Opus 5.6 and GPT-6.3 Astra, called in us-west-2. Each routes
          # each request to us-east-1, us-east-2 or us-west-2, and Bedrock checks the routed request in its destination,
          # so us-east-2 alone denied every call (measured 2026-10-20: 6 of 6 refused on the us-east-2 foundation model).
          # The key is set only on requests that came through one of those exact profiles, so nothing else outside the
          # three regions gains anything: a direct call in us-east-2, any other model or profile, and every other service
          # are still denied. dolphin-aws's news functions, its x-handles role and its openings job are the callers. A negated condition
          # with several values matches when the key equals none of them.
          ArnNotEquals = { "bedrock:InferenceProfileArn" = [local.dolphin_haiku_profile_arn, local.dolphin_sonnet_profile_arn, local.dolphin_sonnet_56_profile_arn, local.dolphin_opus_56_profile_arn, local.dolphin_astra_63_profile_arn] }
        }
      },
      {
        # Leaving the organization would drop this policy; organizations:* is otherwise exempt for the global reads.
        Sid      = "DenyLeavingTheOrganization"
        Effect   = "Deny"
        Action   = "organizations:LeaveOrganization"
        Resource = "*"
      },
      {
        # Actions called in an allowed region that put copies in another one: aws:RequestedRegion sees only the source,
        # and the copy is often made by a service-linked role, which SCPs never cover. The Dolphin account uses none of
        # them; allowing one means adding its destination check here first.
        Sid    = "DenyCrossRegionCopies"
        Effect = "Deny"
        Action = [
          "backup:StartCopyJob",
          "cloudformation:CreateStackInstances",
          "dynamodb:CreateTableReplica",
          "ecr:PutReplicationConfiguration",
          "kms:ReplicateKey",
          "lambda:EnableReplication*",
          "s3:PutReplicationConfiguration",
          "secretsmanager:ReplicateSecretToRegions",
        ]
        Resource = "*"
      },
      {
        # aws:RequestedRegion is the endpoint called, not where a bucket goes: CreateBucket through an allowed endpoint
        # can name another region in LocationConstraint. Denied only when a constraint is given (Null false) and is not
        # one of the three; no constraint means us-east-1, which is allowed.
        Sid      = "DenyBucketsOutsideMonitoredRegions"
        Effect   = "Deny"
        Action   = "s3:CreateBucket"
        Resource = "*"
        Condition = {
          StringNotEquals = { "s3:LocationConstraint" = local.dolphin_security_regions }
          Null            = { "s3:LocationConstraint" = "false" }
        }
      },
    ]
  }
}

resource "aws_organizations_policy" "dolphin_region_deny" {
  name        = "dolphin-region-deny"
  description = "Deny regional actions outside the Dolphin account's monitored regions (dolphin-security.tf)"
  type        = "SERVICE_CONTROL_POLICY"
  content     = jsonencode(local.dolphin_region_scp)
  # The policy type must be enabled on the root first (security-organization.tf).
  depends_on = [aws_organizations_organization.security]
}

resource "aws_organizations_policy_attachment" "dolphin_region_deny" {
  policy_id = aws_organizations_policy.dolphin_region_deny.id
  target_id = aws_organizations_organizational_unit.dolphin.id
}
