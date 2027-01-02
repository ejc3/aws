# The role with which Family's identity service sends sign-in codes (dolphin-labs services/identity/src/mail.ts): one call,
# from one address. The service signs in to it with the same federation token as to its KMS key and its lock tables
# (modules/family-key-broker), so nothing secret is stored for it.

variable "name" {
  type        = string
  description = "The environment's prefix inside its own account: the role is <name>-identity-mail."
  validation {
    condition     = can(regex("^(family-(stage|prod)|costume-stage)$", var.name))
    error_message = "name must be family-stage, family-prod or costume-stage."
  }
}

variable "account_id" {
  type        = string
  description = "The account that holds the role and the sending domain."
  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "account_id must be a 12-digit AWS account id."
  }
}

variable "sender" {
  type        = object({ identity_arn = string, from = string })
  description = "The SES domain identity and the one address mail comes from (modules/app-account's pointer, `email`)."
  validation {
    condition     = can(regex("^arn:aws:ses:[a-z]{2}-[a-z]+-[1-9]:${var.account_id}:identity/[a-z0-9.-]+$", var.sender.identity_arn))
    error_message = "identity_arn must be an SES domain identity in account_id."
  }
  validation {
    condition     = can(regex("^[a-z0-9.-]+@[a-z0-9.-]+$", var.sender.from)) && endswith(var.sender.identity_arn, "identity/${try(split("@", var.sender.from)[1], "")}")
    error_message = "from must be one address at the identity's own domain."
  }
}

variable "configuration_set_arn" {
  type        = string
  default     = null
  description = "The configuration set the identity sends with, if it has one: SES asks for a right on it beside the identity's."
  validation {
    condition     = var.configuration_set_arn == null || can(regex("^arn:aws:ses:[a-z]{2}-[a-z]+-[1-9]:${var.account_id}:configuration-set/[A-Za-z0-9_-]+$", var.configuration_set_arn))
    error_message = "configuration_set_arn must be one SES configuration set in account_id."
  }
}

variable "only_to" {
  type        = string
  default     = null
  description = "The one domain it may mail, and then only with the configuration set above. Null: anybody, which is for production alone."
  validation {
    condition     = var.only_to == null || (can(regex("^([a-z0-9-]+\\.)+[a-z0-9-]+$", var.only_to)) && var.configuration_set_arn != null)
    error_message = "only_to must be one domain, without a wildcard, and needs configuration_set_arn."
  }
}

variable "person" {
  type        = string
  default     = null
  description = "One person's own address that it may mail beside only_to: exactly that one, and nobody else there. In no output."
  validation {
    condition     = var.person == null || (can(regex("^[a-z0-9._+-]+@([a-z0-9-]+\\.)+[a-z0-9-]+$", var.person)) && var.only_to != null)
    error_message = "person must be one address in lower case, without a wildcard, and needs only_to."
  }
}

variable "recipient_identity_arns" {
  type        = list(string)
  default     = []
  description = "In Amazon's sandbox SES also asks for the right on the verified identity of whom it mails. Mail comes from the sender's address all the same."
  validation {
    condition     = alltrue([for arn in var.recipient_identity_arns : can(regex("^${split("identity/", var.sender.identity_arn)[0]}identity/[a-z0-9.-]+$", arn))])
    error_message = "Each must be one SES domain identity beside the sender's own, without a wildcard."
  }
}

variable "confirmed_people" {
  type        = bool
  default     = false
  description = "The same for people: mail may go to every single address that this account has confirmed with Amazon. `*@*` is an address, never a whole domain."
}

variable "federation" {
  type = object({
    oidc_provider_arn = string
    audience          = string
    subject           = string
  })
  description = "The key broker's federation provider, audience and subject (modules/family-key-broker)."
  validation {
    condition     = startswith(var.federation.oidc_provider_arn, "arn:aws:iam::${var.account_id}:oidc-provider/")
    error_message = "oidc_provider_arn must be a federation provider in account_id."
  }
  validation {
    condition     = alltrue([for v in [var.federation.audience, var.federation.subject] : can(regex("^[A-Za-z0-9._:/-]{1,128}$", v))])
    error_message = "audience and subject must be exact values: no wildcards, spaces or empty strings."
  }
}

data "aws_caller_identity" "current" {}

locals {
  people = var.confirmed_people ? ["${split("identity/", var.sender.identity_arn)[0]}identity/*@*"] : []
  # As a list only where there is a person: a single word stays one in the policy.
  only_to = jsondecode(var.person == null ? jsonencode("*@${coalesce(var.only_to, "nobody.invalid")}") : jsonencode(["*@${coalesce(var.only_to, "nobody.invalid")}", var.person]))
  issuer  = split(":oidc-provider/", var.federation.oidc_provider_arn)[1]

  # As modules/family-key-broker's trust: the service's own federation token, for this audience and subject.
  trust_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "FederationIssuerOnly"
      Effect    = "Allow"
      Principal = { Federated = var.federation.oidc_provider_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "${local.issuer}:aud" = var.federation.audience
          "${local.issuer}:sub" = var.federation.subject
        }
        StringEqualsIfExists = { "${local.issuer}:oaud" = var.federation.audience }
      }
    }]
  })

  role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Sid    = "SendFromTheOneAddress"
        Effect = "Allow"
        Action = "ses:SendEmail"
        # In Amazon's sandbox SES also asks for the right on the recipient's own verified identity. Nothing is sent FROM it: the address below.
        Resource = concat(compact([
          var.sender.identity_arn,
          var.configuration_set_arn,
          var.only_to == null ? null : "${split("identity/", var.sender.identity_arn)[0]}identity/${var.only_to}",
        ]), var.recipient_identity_arns, local.people)
        # `ForAllValues` alone also holds where no recipient is stated, so `Null` stands beside it.
        Condition = merge(concat([{ StringEquals = { "ses:FromAddress" = var.sender.from } }], [for to in [local.only_to] : {
          "ForAllValues:StringLike" = { "ses:Recipients" = to }
          Null                      = { "ses:Recipients" = "false" }
        } if var.only_to != null])...)
      },
      {
        Sid       = "NothingElse"
        Effect    = "Deny"
        NotAction = "ses:SendEmail"
        Resource  = "*"
      },
      ], [for to in [local.only_to] : {
        # Also if somebody widens the statement above, or gives the role another one.
        Sid       = "NobodyElse"
        Effect    = "Deny"
        Action    = "ses:SendEmail"
        Resource  = "*"
        Condition = { "ForAnyValue:StringNotLike" = { "ses:Recipients" = to } }
    } if var.only_to != null])
  })
}

resource "aws_iam_role" "mail" {
  name                 = "${var.name}-identity-mail"
  description          = "${var.name}: the identity service sends sign-in codes from one address (ejc3/aws modules/family-identity-mail)."
  max_session_duration = 3600
  assume_role_policy   = local.trust_policy
  tags                 = { Name = "${var.name}-identity-mail", App = split("-", var.name)[0] }

  lifecycle {
    precondition {
      condition     = data.aws_caller_identity.current.account_id == var.account_id
      error_message = "The provider is not in account_id."
    }
  }
}

resource "aws_iam_role_policy" "mail" {
  name   = "send-from-one-address"
  role   = aws_iam_role.mail.id
  policy = local.role_policy
}

# What the service is configured with (services/identity/wrangler.jsonc). None of it is a credential.
output "mail" {
  value = {
    role_arn = aws_iam_role.mail.arn
    region   = split(":", var.sender.identity_arn)[3]
    from     = var.sender.from
  }
}
