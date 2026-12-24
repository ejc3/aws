# The identity broker's AWS side for one Family environment (dolphin-labs docs/family/ENCRYPTION.md 5.3,
# PRODUCTION.md A7): a multi-Region KMS key that wraps the identity instance's root keys, another that people are found
# by (an HMAC key: the instance stores fingerprints of addresses and never an address in clear), their replicas in the
# recovery Region (production only), and the one role allowed to use them, assumable only with a token
# from the instance's own federation issuer. The key is never deleted or disabled by any principal; the
# alarm covers both Regions. No grant, no AWS service and no other role can use the key: the database's
# recovery points are encrypted under keys of their own (proposed; dolphin-labs#3585 asks for the plan's wording to
# say so). Two service control policies from the management account hold the no-deletion rule, the broker's identity
# and the alarm against the account's own administrators.

data "aws_caller_identity" "primary" {
  provider = aws.primary
}
data "aws_region" "primary" {
  provider = aws.primary
}
data "aws_caller_identity" "replica" {
  count    = var.replica_region == null ? 0 : 1
  provider = aws.replica
}
data "aws_region" "replica" {
  count    = var.replica_region == null ? 0 : 1
  provider = aws.replica
}

locals {
  tags = { Purpose = "${var.name}-key-broker", Managed = "terraform" }
  # Both providers must apply as the administering role: the key policies' lockout check and the account guard
  # refuse every other principal's changes to the keys and the broker role.
  admin_session_prefix = "arn:aws:sts::${var.account_id}:assumed-role/${element(split("/", var.key_admin_role_arn), 1)}/"
}

# ------------------------------------------------------------------------------------------ federation
# IAM connects to the issuer when the provider is created (no thumbprint is given), and STS reads its discovery
# document and keys to verify tokens. With no thumbprint, STS trusts the issuer's certificate through its own store of
# public CAs; the stored thumbprint matters only if the issuer's TLS, or the host of its keys, falls outside that. So the issuer serves those two, reachable from AWS without
# a Cloudflare Access sign-in, before an environment is switched on (K1's issuer-only first step).
resource "aws_iam_openid_connect_provider" "federation" {
  provider       = aws.primary
  url            = var.federation.issuer_url
  client_id_list = [var.federation.audience]
  tags           = local.tags
  depends_on     = [aws_organizations_policy_attachment.identity_guard]
  lifecycle {
    precondition {
      condition     = data.aws_caller_identity.primary.account_id == var.account_id && data.aws_region.primary.region == var.primary_region
      error_message = "aws.primary must be ${var.primary_region} in account_id."
    }
    precondition {
      condition     = startswith(data.aws_caller_identity.primary.arn, local.admin_session_prefix)
      error_message = "aws.primary must apply as key_admin_role_arn."
    }
  }
}

resource "aws_iam_role" "broker" {
  provider             = aws.primary
  name                 = local.role_name
  description          = "${var.name}: the identity broker's only path to its KMS keys (ejc3/aws modules/family-key-broker)."
  max_session_duration = 3600
  assume_role_policy   = local.trust_policy
  tags                 = local.tags
  depends_on           = [aws_iam_openid_connect_provider.federation]
  # The key policies know this role by its unique id: a role made again under the same name is not the broker.
  lifecycle {
    prevent_destroy = true
  }
}

# The role's guard (policies.tf): nothing but Encrypt and Decrypt on the wrapping keys and GenerateMac on the finding ones.
resource "aws_iam_role_policy" "broker_guard" {
  provider = aws.primary
  name     = "only-the-broker-keys"
  role     = aws_iam_role.broker.id
  policy   = local.broker_guard_policy
}

# ------------------------------------------------------------------------------------------ keys
resource "aws_kms_key" "primary" {
  provider                           = aws.primary
  description                        = "${var.name}: wraps the identity broker's root keys. Never deleted (ejc3/aws modules/family-key-broker)."
  key_usage                          = "ENCRYPT_DECRYPT"
  customer_master_key_spec           = "SYMMETRIC_DEFAULT"
  multi_region                       = true
  enable_key_rotation                = true
  deletion_window_in_days            = 30
  is_enabled                         = true
  bypass_policy_lockout_safety_check = false
  policy                             = local.key_policies.primary
  tags                               = local.tags
  # KMS refuses a policy that names a principal that does not exist yet.
  depends_on = [aws_iam_role.broker]
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_kms_alias" "primary" {
  provider      = aws.primary
  name          = "alias/${local.role_name}"
  target_key_id = aws_kms_key.primary.key_id
}

resource "aws_kms_replica_key" "replica" {
  count                              = var.replica_region == null ? 0 : 1
  provider                           = aws.replica
  primary_key_arn                    = aws_kms_key.primary.arn
  description                        = "${var.name}: replica of the broker's key in the recovery Region. Never deleted (ejc3/aws modules/family-key-broker)."
  deletion_window_in_days            = 30
  enabled                            = true
  bypass_policy_lockout_safety_check = false
  policy                             = local.key_policies.replica
  tags                               = local.tags
  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = data.aws_caller_identity.replica[0].account_id == var.account_id && data.aws_region.replica[0].region == var.replica_region
      error_message = "aws.replica must be ${coalesce(var.replica_region, "-")} in account_id."
    }
    precondition {
      condition     = startswith(data.aws_caller_identity.replica[0].arn, local.admin_session_prefix)
      error_message = "aws.replica must apply as key_admin_role_arn."
    }
  }
}

resource "aws_kms_alias" "replica" {
  count         = var.replica_region == null ? 0 : 1
  provider      = aws.replica
  name          = "alias/${local.role_name}"
  target_key_id = aws_kms_replica_key.replica[0].key_id
}

# The key that people are found by. Lost, nobody could be told from somebody new, so it is kept as the wrapping key is.
# KMS rotates no HMAC key.
resource "aws_kms_key" "find" {
  provider                           = aws.primary
  description                        = "${var.name}: the fingerprints that the identity service finds people by. Never deleted (ejc3/aws modules/family-key-broker)."
  key_usage                          = "GENERATE_VERIFY_MAC"
  customer_master_key_spec           = "HMAC_256"
  multi_region                       = true
  enable_key_rotation                = false
  deletion_window_in_days            = 30
  is_enabled                         = true
  bypass_policy_lockout_safety_check = false
  policy                             = local.find_key_policies.primary
  tags                               = local.tags
  depends_on                         = [aws_iam_role.broker]
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_kms_alias" "find" {
  provider      = aws.primary
  name          = "alias/${local.role_name}-find"
  target_key_id = aws_kms_key.find.key_id
}

resource "aws_kms_replica_key" "find" {
  count                              = var.replica_region == null ? 0 : 1
  provider                           = aws.replica
  primary_key_arn                    = aws_kms_key.find.arn
  description                        = "${var.name}: replica of the finding key in the recovery Region. Never deleted (ejc3/aws modules/family-key-broker)."
  deletion_window_in_days            = 30
  enabled                            = true
  bypass_policy_lockout_safety_check = false
  policy                             = local.find_key_policies.replica
  tags                               = local.tags
  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = data.aws_caller_identity.replica[0].account_id == var.account_id && data.aws_region.replica[0].region == var.replica_region
      error_message = "aws.replica must be ${coalesce(var.replica_region, "-")} in account_id."
    }
    precondition {
      condition     = startswith(data.aws_caller_identity.replica[0].arn, local.admin_session_prefix)
      error_message = "aws.replica must apply as key_admin_role_arn."
    }
  }
}

resource "aws_kms_alias" "find_replica" {
  count         = var.replica_region == null ? 0 : 1
  provider      = aws.replica
  name          = "alias/${local.role_name}-find"
  target_key_id = aws_kms_replica_key.find[0].key_id
}

locals {
  key_arns = concat([aws_kms_key.primary.arn], aws_kms_replica_key.replica[*].arn)

  find_key_arns = concat([aws_kms_key.find.arn], aws_kms_replica_key.find[*].arn)
}

# ------------------------------------------------------------------------------------------ account guards
# In the management account (the default provider), attached to the environment's account only: two of the ten
# service control policies Organizations allows on an account. The identity guard comes first, before anything it
# protects exists; the key guard follows the keys. While these blocks keep prevent_destroy, switching an environment
# off again is a plan that fails, as it is for the keys and the broker role. Deleting the module call or these blocks
# would remove that protection, so a plan that destroys or replaces a guard is refused in review.
resource "aws_organizations_policy" "identity_guard" {
  name        = "${var.name}-key-broker-identity-guard"
  description = "${var.name}: only the administering role changes the broker role, its federation provider, itself or the key alarm (ejc3/aws modules/family-key-broker)."
  type        = "SERVICE_CONTROL_POLICY"
  content     = local.identity_guard_policy
  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = length(local.identity_guard_policy) <= 5120
      error_message = "The identity guard must stay under this module's 5,120-character cap (Organizations allows 10,240)."
    }
  }
}

resource "aws_organizations_policy_attachment" "identity_guard" {
  policy_id = aws_organizations_policy.identity_guard.id
  target_id = var.account_id
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_organizations_policy" "key_guard" {
  name        = "${var.name}-key-broker-key-guard"
  description = "${var.name}: nobody deletes, disables or grants on the broker's keys, or re-policies them without KMS's lockout check (ejc3/aws modules/family-key-broker)."
  type        = "SERVICE_CONTROL_POLICY"
  content     = local.key_guard_policy
  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = length(local.key_guard_policy) <= 5120
      error_message = "The key guard must stay under this module's 5,120-character cap (Organizations allows 10,240)."
    }
  }
}

resource "aws_organizations_policy_attachment" "key_guard" {
  policy_id = aws_organizations_policy.key_guard.id
  target_id = var.account_id
  lifecycle {
    prevent_destroy = true
  }
}

# ------------------------------------------------------------------------------------------ alarm
resource "aws_cloudwatch_event_rule" "guard_primary" {
  count         = var.alarm_topic_arn == null ? 0 : 1
  provider      = aws.primary
  name          = local.guard_rule_name
  description   = "Pages the owner on any attempt to delete, disable or re-policy a KMS key, in this Region or forwarded from the recovery Region (ejc3/aws modules/family-key-broker)."
  event_pattern = local.guard_event_pattern
  tags          = local.tags
  depends_on    = [aws_organizations_policy_attachment.identity_guard]
}

# EventBridge publishes through a role of its own, which only the primary guard rule may assume.
resource "aws_iam_role" "guard_publish" {
  count              = var.alarm_topic_arn == null ? 0 : 1
  provider           = aws.primary
  name               = "${local.guard_rule_name}-publish"
  description        = "Lets the key guard rule publish to the alert topic (ejc3/aws modules/family-key-broker)."
  assume_role_policy = local.publish_trust_policy
  tags               = local.tags
  depends_on         = [aws_organizations_policy_attachment.identity_guard]
}

resource "aws_iam_role_policy" "guard_publish" {
  count    = var.alarm_topic_arn == null ? 0 : 1
  provider = aws.primary
  name     = "publish-to-the-alert-topic"
  role     = aws_iam_role.guard_publish[0].id
  policy   = local.publish_policy
}

resource "aws_cloudwatch_event_target" "guard_primary" {
  count      = var.alarm_topic_arn == null ? 0 : 1
  provider   = aws.primary
  rule       = aws_cloudwatch_event_rule.guard_primary[0].name
  target_id  = "alarm-topic"
  arn        = var.alarm_topic_arn
  role_arn   = aws_iam_role.guard_publish[0].arn
  depends_on = [aws_iam_role_policy.guard_publish]
}

# A page that fails to deliver (the publish role refused, by the topic or its key) pages through CloudWatch's own path,
# which A6's topic policy allows with the module's alarm_topic_statement output. A failed forward from the recovery
# Region is not alarmed here: its metrics stay in that Region (dolphin-labs#3585 tracks it for O8).
resource "aws_cloudwatch_metric_alarm" "guard_delivery" {
  count               = var.alarm_topic_arn == null ? 0 : 1
  provider            = aws.primary
  alarm_name          = "${local.guard_rule_name}-delivery-failed"
  alarm_description   = "The KMS key guard rule failed to deliver to the alert topic (ejc3/aws modules/family-key-broker)."
  namespace           = "AWS/Events"
  metric_name         = "FailedInvocations"
  dimensions          = { RuleName = aws_cloudwatch_event_rule.guard_primary[0].name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [var.alarm_topic_arn]
  tags                = local.tags
  depends_on          = [aws_organizations_policy_attachment.identity_guard]
}

resource "aws_iam_role" "guard_forward" {
  count              = var.replica_region == null ? 0 : 1
  provider           = aws.primary
  name               = "${local.guard_rule_name}-forward"
  description        = "Lets the recovery Region's key guard rule send its events to the primary Region's default bus."
  assume_role_policy = local.forward_trust_policy
  tags               = local.tags
  depends_on         = [aws_organizations_policy_attachment.identity_guard]
}

resource "aws_iam_role_policy" "guard_forward" {
  count    = var.replica_region == null ? 0 : 1
  provider = aws.primary
  name     = "put-events-on-the-primary-default-bus"
  role     = aws_iam_role.guard_forward[0].id
  policy   = local.forward_policy
}

resource "aws_cloudwatch_event_rule" "guard_replica" {
  count         = var.replica_region == null ? 0 : 1
  provider      = aws.replica
  name          = local.guard_rule_name
  description   = "Sends any attempt to delete, disable or re-policy a KMS key in this Region to the primary Region's guard (ejc3/aws modules/family-key-broker)."
  event_pattern = local.guard_event_pattern
  tags          = local.tags
  depends_on    = [aws_organizations_policy_attachment.identity_guard]
}

resource "aws_cloudwatch_event_target" "guard_replica" {
  count      = var.replica_region == null ? 0 : 1
  provider   = aws.replica
  rule       = aws_cloudwatch_event_rule.guard_replica[0].name
  target_id  = "primary-region-bus"
  arn        = local.primary_default_bus_arn
  role_arn   = aws_iam_role.guard_forward[0].arn
  depends_on = [aws_iam_role_policy.guard_forward]
}
