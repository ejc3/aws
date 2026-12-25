# Every policy here is built from the module's inputs alone (and the keys' ARNs, for the role's guard), never
# from another resource attribute, so scripts/test-family-key-broker.py renders this one block with Terraform's
# own console and checks who may do what, offline. Keep it that way: no resource or data source in this block.
#
# A negated condition (ArnNotEquals, StringNotEquals) is true when the request lacks the key, so a deny that uses
# one also refuses a caller without it, such as an AWS service, which has no aws:PrincipalArn (IAM's condition
# operators page). The IfExists forms would add nothing.
locals {
  role_name         = "${var.name}-key-broker"
  guard_rule_name   = "${var.name}-key-guard"
  broker_role_arn   = "arn:aws:iam::${var.account_id}:role/${local.role_name}"
  issuer_host_path  = trimprefix(var.federation.issuer_url, "https://")
  oidc_provider_arn = "arn:aws:iam::${var.account_id}:oidc-provider/${local.issuer_host_path}"

  # Not an input: services/identity/src/keywrap.ts kmsWrapper binds each root key to {"dolphin-identity": context},
  # and keychain.ts wraps only root keys through it, with rootContext "root/<id>/<scope type>/<scope id>". A
  # change here is a change there, in the same review.
  encryption_context = { key = "dolphin-identity", value_patterns = ["root/*"] }

  # What the administering role may do. Nothing here uses the key, deletes it or disables it.
  key_admin_read_actions = [
    "kms:DescribeKey",
    "kms:GetKeyPolicy",
    "kms:GetKeyRotationStatus",
    "kms:ListKeyPolicies",
    "kms:ListKeyRotations",
    "kms:ListResourceTags",
  ]
  key_admin_write_actions = [
    "kms:CancelKeyDeletion",
    "kms:CreateAlias",
    "kms:DeleteAlias",
    "kms:EnableKey",
    "kms:EnableKeyRotation",
    "kms:PutKeyPolicy",
    "kms:TagResource",
    "kms:UntagResource",
    "kms:UpdateAlias",
    "kms:UpdateKeyDescription",
  ]
  # Refused to every other principal. Reads are not denied, only not granted, so a later grant to a reader such as
  # IAM Access Analyzer needs no change to the denies.
  # DisableKeyRotation, RotateKeyOnDemand and UpdatePrimaryRegion are allowed to nobody: KMS rotates the key yearly
  # by itself, and moving the primary takes a reviewed policy change.
  key_admin_only_actions = concat(local.key_admin_write_actions, [
    "kms:DisableKeyRotation",
    "kms:ReplicateKey",
    "kms:RotateKeyOnDemand",
    "kms:UpdatePrimaryRegion",
  ])
  # Only the broker may use the key, and only for these two.
  broker_actions = ["kms:Decrypt", "kms:Encrypt"]
  key_use_actions = [
    "kms:Decrypt",
    "kms:Encrypt",
    "kms:GenerateDataKey*",
    "kms:ReEncrypt*",
  ]

  # One statement list for both keys. The replica's policy differs only in having no replication grant:
  # a replica cannot be replicated. KMS never copies a key policy between Regions, so both are written.
  key_statements = {
    for role in ["primary", "replica"] : role => concat(
      [
        {
          Sid       = "AdministerWithoutUse"
          Effect    = "Allow"
          Principal = { AWS = var.key_admin_role_arn }
          Action    = concat(local.key_admin_read_actions, local.key_admin_write_actions)
          Resource  = "*"
        },
        {
          # The root keys only: services/identity's kmsWrapper sends this one context key with every call.
          # A string condition on the value fails when the context is absent; ForAllValues refuses extra keys.
          Sid       = "BrokerWrapsAndUnwrapsRootKeys"
          Effect    = "Allow"
          Principal = { AWS = local.broker_role_arn }
          Action    = local.broker_actions
          Resource  = "*"
          Condition = {
            StringLike                  = { "kms:EncryptionContext:${local.encryption_context.key}" = local.encryption_context.value_patterns }
            "ForAllValues:StringEquals" = { "kms:EncryptionContextKeys" = [local.encryption_context.key] }
          }
        },
      ],
      # A whole restore, which runs in the account of the copies (var.restore): as the broker, but only from its own network and in a session that an approval made. The primary alone.
      [for statement in [{
        Sid       = "ARestoreWrapsAndUnwrapsRootKeys"
        Effect    = "Allow"
        Principal = { AWS = try(var.restore.role_arn, "") }
        Action    = local.broker_actions
        Resource  = "*"
        Condition = {
          StringLike                  = { "kms:EncryptionContext:${local.encryption_context.key}" = local.encryption_context.value_patterns, "aws:SourceIdentity" = "approval-*" }
          StringEquals                = { "aws:SourceVpc" = try(var.restore.vpc, "none") }
          "ForAllValues:StringEquals" = { "kms:EncryptionContextKeys" = [local.encryption_context.key] }
        }
      }] : statement if var.restore != null && role == "primary"],
      role == "primary" && var.replica_region != null ? [{
        Sid       = "ReplicateOnlyToTheRecoveryRegion"
        Effect    = "Allow"
        Principal = { AWS = var.key_admin_role_arn }
        Action    = "kms:ReplicateKey"
        Resource  = "*"
        Condition = { StringEquals = { "kms:ReplicaRegion" = var.replica_region } }
      }] : [],
      [
        {
          # No exception for any principal, the administering role included. Deleting or disabling the key
          # takes a reviewed change that first removes this statement, and PutKeyPolicy pages the owner.
          Sid       = "NeverDeletedOrDisabled"
          Effect    = "Deny"
          Principal = "*"
          Action    = ["kms:DisableKey", "kms:ScheduleKeyDeletion"]
          Resource  = "*"
        },
        {
          # No grants: no AWS service (RDS, Backup, S3) and no other principal can use this key through one.
          # The database's recovery points are encrypted under keys of their own.
          Sid       = "NoGrants"
          Effect    = "Deny"
          Principal = "*"
          Action    = "kms:CreateGrant"
          Resource  = "*"
        },
        {
          Sid       = "NoUseButTheBroker"
          Effect    = "Deny"
          Principal = "*"
          Action    = local.key_use_actions
          Resource  = "*"
          Condition = { ArnNotEquals = { "aws:PrincipalArn" = jsondecode(var.restore != null && role == "primary" ? jsonencode([local.broker_role_arn, var.restore.role_arn]) : jsonencode(local.broker_role_arn)) } }
        },
        {
          Sid       = "NoAdministrationButTheAdministeringRole"
          Effect    = "Deny"
          Principal = "*"
          Action    = local.key_admin_only_actions
          Resource  = "*"
          Condition = { ArnNotEquals = { "aws:PrincipalArn" = var.key_admin_role_arn } }
        },
        {
          Sid       = "NoReplicaOutsideTheRecoveryRegion"
          Effect    = "Deny"
          Principal = "*"
          Action    = "kms:ReplicateKey"
          Resource  = "*"
          # Only production's primary may be replicated, and only there; a replica or staging's key, never.
          Condition = role == "primary" && var.replica_region != null ? { StringNotEquals = { "kms:ReplicaRegion" = var.replica_region } } : null
        },
      ],
    )
  }
  # The key that people are found by (services/identity/src/finder.ts): the service stores a fingerprint of an address
  # or a provider's id and never the thing itself, and makes it with GenerateMac under this key. An HMAC key cannot be
  # rotated: KMS offers no rotation for one, and under other key material everybody would look new. What
  # ends an old fingerprint is a second secret of the service's own, replaced weekly (dolphin-labs#7729).
  # Its policy is the wrapping key's, with its own use: GenerateMac with the one algorithm, for the broker.
  # VerifyMac is for nobody, since it answers a guess, and so is every other use.
  find_actions     = ["kms:GenerateMac"]
  find_use_actions = concat(local.key_use_actions, ["kms:GenerateMac", "kms:VerifyMac"])
  find_statements = {
    for role in ["primary", "replica"] : role => [
      for s in local.key_statements[role] : jsondecode(
        s.Sid == "BrokerWrapsAndUnwrapsRootKeys" ? jsonencode({
          Sid       = "BrokerMakesFingerprints"
          Effect    = "Allow"
          Principal = { AWS = local.broker_role_arn }
          Action    = local.find_actions
          Resource  = "*"
          Condition = { StringEquals = { "kms:MacAlgorithm" = "HMAC_SHA_256" } }
        }) :
        # and for nobody else, a restore neither
        s.Sid == "NoUseButTheBroker" ? jsonencode(merge(s, { Action = local.find_use_actions, Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.broker_role_arn } } })) :
        jsonencode(s)
      ) if s.Sid != "ARestoreWrapsAndUnwrapsRootKeys"
    ]
  }
  key_policies = {
    for role, statements in local.key_statements : role => jsonencode({
      Version   = "2012-10-17"
      Statement = [for s in statements : { for k, v in s : k => v if v != null }]
    })
  }

  find_key_policies = {
    for role, statements in local.find_statements : role => jsonencode({
      Version   = "2012-10-17"
      Statement = [for s in statements : { for k, v in s : k => v if v != null }]
    })
  }

  # The broker role: assumable only with a token from the federation issuer, for this audience and subject.
  # IAM reads :aud from the token's azp claim when it has one, and then the token's own aud is :oaud. The issuer
  # signs these tokens with one aud and no azp (K1), and :oaud, whenever IAM sets it, must be the audience too.
  trust_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "FederationIssuerOnly"
      Effect    = "Allow"
      Principal = { Federated = local.oidc_provider_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "${local.issuer_host_path}:aud" = var.federation.audience
          "${local.issuer_host_path}:sub" = var.federation.subject
        }
        StringEqualsIfExists = { "${local.issuer_host_path}:oaud" = var.federation.audience }
      }
    }]
  })

  # The role holds no allow of its own: the key policies are the grant. This guard keeps it to those three calls, each
  # on its own keys, whatever is attached to it later. local.key_arns and find_key_arns are main.tf's (the keys' ARNs);
  # the offline test gives it fixture ARNs.
  broker_guard_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "NothingElse"
        Effect    = "Deny"
        NotAction = concat(local.broker_actions, local.find_actions)
        Resource  = "*"
      },
      {
        Sid         = "NoOtherKey"
        Effect      = "Deny"
        Action      = local.broker_actions
        NotResource = local.key_arns
      },
      {
        Sid         = "NoOtherFingerprintKey"
        Effect      = "Deny"
        Action      = local.find_actions
        NotResource = local.find_key_arns
      },
    ]
  })

  # The account guards: two service control policies the management account attaches to the environment's account.
  # The administering role can rewrite a key policy, and any IAM administrator in the account (the workload's own
  # apply role has AdministratorAccess) could rewrite the broker role's trust or the alarm. The guards hold from
  # outside the account; lifting either is an Organizations change, which only the management account makes.
  # What they leave to the administering role (rewriting a key policy or the broker's trust) is the jumpbox's,
  # reviewed in this repository, and a key-policy change pages the owner.
  #
  # The identity guard names only what the inputs name, so it is attached before anything else is made. The key guard
  # names the keys, so it follows them.
  guarded_iam_actions = [
    "iam:AddClientIDToOpenIDConnectProvider",
    "iam:AttachRolePolicy",
    "iam:DeleteOpenIDConnectProvider",
    "iam:DeleteRolePermissionsBoundary",
    "iam:DeleteRolePolicy",
    "iam:DetachRolePolicy",
    "iam:PutRolePermissionsBoundary",
    "iam:PutRolePolicy",
    "iam:RemoveClientIDFromOpenIDConnectProvider",
    "iam:TagOpenIDConnectProvider",
    "iam:TagRole",
    "iam:UntagOpenIDConnectProvider",
    "iam:UntagRole",
    "iam:UpdateAssumeRolePolicy",
    "iam:UpdateOpenIDConnectProviderThumbprint",
    "iam:UpdateRole",
    "iam:UpdateRoleDescription",
  ]
  alarm_on        = var.alarm_topic_arn != null
  forward_role    = "arn:aws:iam::${var.account_id}:role/${local.guard_rule_name}-forward"
  publish_role    = "arn:aws:iam::${var.account_id}:role/${local.guard_rule_name}-publish"
  delivery_alarm  = "arn:aws:cloudwatch:${var.primary_region}:${var.account_id}:alarm:${local.guard_rule_name}-delivery-failed"
  alarm_roles     = local.alarm_on ? concat([local.publish_role], var.replica_region == null ? [] : [local.forward_role]) : []
  alarm_resources = local.alarm_on ? concat([local.primary_guard_rule_arn, local.delivery_alarm], compact([local.replica_guard_rule_arn]), local.alarm_roles) : []
  identity_guard_policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [
        {
          # KMS knows a role in a key policy by its unique id: a role deleted and made again is not the same principal.
          Sid      = "BrokerAndAdministeringRolesNeverDeletedOrPassed"
          Effect   = "Deny"
          Action   = ["iam:DeleteRole", "iam:PassRole"]
          Resource = [local.broker_role_arn, var.key_admin_role_arn]
        },
        {
          Sid       = "IdentityChangedOnlyByTheAdministeringRole"
          Effect    = "Deny"
          Action    = local.guarded_iam_actions
          Resource  = concat([local.broker_role_arn, var.key_admin_role_arn, local.oidc_provider_arn], local.alarm_roles)
          Condition = { ArnNotEquals = { "aws:PrincipalArn" = var.key_admin_role_arn } }
        },
      ],
      # A1 opens EventBridge in the recovery Region for this alarm alone; nothing else there may use it, so no rule
      # there forwards anything elsewhere.
      var.replica_region == null ? [] : [{
        Sid         = "RecoveryRegionEventBridgeOnlyForTheKeyGuard"
        Effect      = "Deny"
        Action      = ["events:DeleteRule", "events:EnableRule", "events:PutRule", "events:PutTargets", "events:RemoveTargets", "events:TagResource", "events:UntagResource"]
        NotResource = local.replica_guard_rule_arn
        Condition   = { StringEquals = { "aws:RequestedRegion" = var.replica_region } }
      }],
      local.alarm_on ? [{
        Sid    = "AlarmChangedOnlyByTheAdministeringRole"
        Effect = "Deny"
        Action = [
          "cloudwatch:DeleteAlarms",
          "cloudwatch:DisableAlarmActions",
          "cloudwatch:PutMetricAlarm",
          "events:DeleteRule",
          "events:DisableRule",
          "events:PutRule",
          "events:PutTargets",
          "events:RemoveTargets",
          "iam:DeleteRole",
        ]
        Resource  = local.alarm_resources
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = var.key_admin_role_arn } }
      }] : [],
    )
  })
  key_guard_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # No exception, the administering role included.
        Sid      = "KeysNeverDeletedDisabledOrGranted"
        Effect   = "Deny"
        Action   = ["kms:CreateGrant", "kms:DisableKey", "kms:ScheduleKeyDeletion"]
        Resource = concat(local.key_arns, local.find_key_arns)
      },
      {
        # KMS refuses a policy that would leave the caller unable to change it again, unless the call asks it not to
        # check. Nobody may ask: a policy without its administrator cannot be repaired from inside the account.
        Sid       = "NoPolicyWithoutItsAdministrator"
        Effect    = "Deny"
        Action    = "kms:PutKeyPolicy"
        Resource  = concat(local.key_arns, local.find_key_arns)
        Condition = { Bool = { "kms:BypassPolicyLockoutSafetyCheck" = "true" } }
      },
    ]
  })

  # The alarm's publishing paths. EventBridge publishes to the topic through its own role, which only the primary
  # guard rule may assume; the delivery alarm publishes as CloudWatch, which A6's topic policy must allow with the
  # statement below. If the topic is encrypted, the publish role may use its key only through SNS in this Region.
  primary_guard_rule_arn = "arn:aws:events:${var.primary_region}:${var.account_id}:rule/${local.guard_rule_name}"
  publish_trust_policy = local.alarm_on ? jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = var.account_id }
        ArnEquals    = { "aws:SourceArn" = local.primary_guard_rule_arn }
      }
    }]
  }) : null
  publish_policy = local.alarm_on ? jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "sns:Publish"
        Resource = var.alarm_topic_arn
      },
      {
        Effect    = "Allow"
        Action    = ["kms:Decrypt", "kms:GenerateDataKey*"]
        Resource  = "*"
        Condition = { StringEquals = { "kms:ViaService" = "sns.${var.primary_region}.amazonaws.com" } }
      },
    ]
  }) : null
  alarm_topic_statement = local.alarm_on ? {
    Sid       = "KeyGuardDelivery${replace(title(replace(var.name, "-", " ")), " ", "")}"
    Effect    = "Allow"
    Principal = { Service = "cloudwatch.amazonaws.com" }
    Action    = "sns:Publish"
    Resource  = var.alarm_topic_arn
    Condition = {
      ArnEquals    = { "aws:SourceArn" = local.delivery_alarm }
      StringEquals = { "aws:SourceAccount" = var.account_id }
    }
  } : null

  # The alarm: any attempt, allowed or refused, to delete, disable or re-policy a key in the account's Region.
  # The pattern names no key, so a refused call that CloudTrail records without the key's ARN still matches.
  guard_event_names = [
    "CancelKeyDeletion",
    "DisableKey",
    "DisableKeyRotation",
    "PutKeyPolicy",
    "ReplicateKey",
    "ScheduleKeyDeletion",
    "UpdatePrimaryRegion",
  ]
  guard_event_pattern = jsonencode({
    source        = ["aws.kms"]
    "detail-type" = ["AWS API Call via CloudTrail"]
    detail = {
      eventSource = ["kms.amazonaws.com"]
      eventName   = local.guard_event_names
    }
  })
  primary_default_bus_arn = "arn:aws:events:${var.primary_region}:${var.account_id}:event-bus/default"
  replica_guard_rule_arn  = var.replica_region == null ? null : "arn:aws:events:${var.replica_region}:${var.account_id}:rule/${local.guard_rule_name}"
  # EventBridge is regional: the replica Region's rule sends its events to the primary Region's default bus,
  # where the primary rule (whose pattern names no Region) passes them to the topic.
  forward_trust_policy = var.replica_region == null ? null : jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = var.account_id }
        ArnEquals    = { "aws:SourceArn" = local.replica_guard_rule_arn }
      }
    }]
  })
  forward_policy = var.replica_region == null ? null : jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "events:PutEvents"
      Resource = local.primary_default_bus_arn
    }]
  })
}
