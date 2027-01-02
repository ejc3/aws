# Mocked plans: no credentials, no network.
mock_provider "aws" {
  override_data {
    target = data.aws_caller_identity.current
    values = { account_id = "111122223333" }
  }
}

variables {
  name       = "family-stage"
  account_id = "111122223333"
  sender = {
    identity_arn = "arn:aws:ses:us-west-1:111122223333:identity/mail.example.com"
    from         = "sign-in@mail.example.com"
  }
  federation = {
    oidc_provider_arn = "arn:aws:iam::111122223333:oidc-provider/identity.example.com/aws-federation"
    audience          = "sts.amazonaws.com"
    subject           = "example-directory"
  }
}

run "one_call_from_one_address" {
  command = plan
  assert {
    condition = jsondecode(aws_iam_role_policy.mail.policy).Statement == jsondecode(jsonencode([
      {
        Sid       = "SendFromTheOneAddress", Effect = "Allow", Action = "ses:SendEmail"
        Resource  = ["arn:aws:ses:us-west-1:111122223333:identity/mail.example.com"]
        Condition = { StringEquals = { "ses:FromAddress" = "sign-in@mail.example.com" } }
      },
      { Sid = "NothingElse", Effect = "Deny", NotAction = "ses:SendEmail", Resource = "*" },
    ]))
    error_message = "The role may send from the one address, and nothing else."
  }
  assert {
    condition = jsondecode(aws_iam_role.mail.assume_role_policy).Statement[0].Condition.StringEquals == {
      "identity.example.com/aws-federation:aud" = "sts.amazonaws.com"
      "identity.example.com/aws-federation:sub" = "example-directory"
    } && length(jsondecode(aws_iam_role.mail.assume_role_policy).Statement) == 1
    error_message = "Only the service's own federation token takes the role."
  }
}

run "with_a_configuration_set_a_right_on_both_and_still_one_address" {
  command = plan
  variables { configuration_set_arn = "arn:aws:ses:us-west-1:111122223333:configuration-set/example" }
  assert {
    condition = jsondecode(aws_iam_role_policy.mail.policy).Statement[0] == jsondecode(jsonencode({
      Sid       = "SendFromTheOneAddress", Effect = "Allow", Action = "ses:SendEmail"
      Resource  = ["arn:aws:ses:us-west-1:111122223333:identity/mail.example.com", "arn:aws:ses:us-west-1:111122223333:configuration-set/example"]
      Condition = { StringEquals = { "ses:FromAddress" = "sign-in@mail.example.com" } }
    }))
    error_message = "The set is one more thing to send with, not one more address."
  }
}

run "to_one_domain_alone_and_with_the_set" {
  command = plan
  variables {
    configuration_set_arn = "arn:aws:ses:us-west-1:111122223333:configuration-set/example"
    only_to               = "test.example.com"
  }
  assert {
    condition = jsondecode(aws_iam_role_policy.mail.policy).Statement == jsondecode(jsonencode([
      {
        Sid = "SendFromTheOneAddress", Effect = "Allow", Action = "ses:SendEmail"
        Resource = [
          "arn:aws:ses:us-west-1:111122223333:identity/mail.example.com",
          "arn:aws:ses:us-west-1:111122223333:configuration-set/example",
          "arn:aws:ses:us-west-1:111122223333:identity/test.example.com",
        ]
        Condition = {
          StringEquals              = { "ses:FromAddress" = "sign-in@mail.example.com" }
          "ForAllValues:StringLike" = { "ses:Recipients" = "*@test.example.com" }
          Null                      = { "ses:Recipients" = "false" }
        }
      },
      { Sid = "NothingElse", Effect = "Deny", NotAction = "ses:SendEmail", Resource = "*" },
      {
        Sid       = "NobodyElse", Effect = "Deny", Action = "ses:SendEmail", Resource = "*"
        Condition = { "ForAnyValue:StringNotLike" = { "ses:Recipients" = "*@test.example.com" } }
      },
    ]))
    error_message = "Only to that domain, never without a recipient, and anybody else is refused expressly."
  }
}

run "and_to_one_person_by_their_whole_address" {
  command = plan
  variables {
    configuration_set_arn = "arn:aws:ses:us-west-1:111122223333:configuration-set/example"
    only_to               = "test.example.com"
    person                = "pat@example.net"
  }
  assert {
    condition = jsonencode([for s in jsondecode(aws_iam_role_policy.mail.policy).Statement : [s.Effect, try(s.Condition["ForAllValues:StringLike"], s.Condition["ForAnyValue:StringNotLike"], null)]]) == jsonencode([
      ["Allow", { "ses:Recipients" = ["*@test.example.com", "pat@example.net"] }],
      ["Deny", null],
      ["Deny", { "ses:Recipients" = ["*@test.example.com", "pat@example.net"] }],
    ])
    error_message = "That one address beside the domain, in what is allowed and in what is refused, and nobody else at theirs."
  }
}

run "a_person_is_no_wildcard" {
  command = plan
  variables {
    configuration_set_arn = "arn:aws:ses:us-west-1:111122223333:configuration-set/example"
    only_to               = "test.example.com"
    person                = "*@example.net"
  }
  expect_failures = [var.person]
}

run "a_person_is_only_beside_a_domain" {
  command = plan
  variables { person = "pat@example.net" }
  expect_failures = [var.person]
}

run "one_domain_needs_the_set" {
  command = plan
  variables { only_to = "test.example.com" }
  expect_failures = [var.only_to]
}

run "any_domain_is_refused" {
  command = plan
  variables {
    configuration_set_arn = "arn:aws:ses:us-west-1:111122223333:configuration-set/example"
    only_to               = "*.example.com"
  }
  expect_failures = [var.only_to]
}

run "whom_the_sandbox_lets_it_mail_is_one_more_right_and_still_one_address" {
  command = plan
  variables { recipient_identity_arns = ["arn:aws:ses:us-west-1:111122223333:identity/inbox.example.com"] }
  assert {
    condition = jsondecode(aws_iam_role_policy.mail.policy).Statement[0] == jsondecode(jsonencode({
      Sid       = "SendFromTheOneAddress", Effect = "Allow", Action = "ses:SendEmail"
      Resource  = ["arn:aws:ses:us-west-1:111122223333:identity/mail.example.com", "arn:aws:ses:us-west-1:111122223333:identity/inbox.example.com"]
      Condition = { StringEquals = { "ses:FromAddress" = "sign-in@mail.example.com" } }
    }))
    error_message = "Nothing may be sent from the recipient's domain."
  }
}

run "confirmed_people_are_single_addresses_and_still_one_sender" {
  command = plan
  variables { confirmed_people = true }
  assert {
    condition = jsondecode(aws_iam_role_policy.mail.policy).Statement[0] == jsondecode(jsonencode({
      Sid       = "SendFromTheOneAddress", Effect = "Allow", Action = "ses:SendEmail"
      Resource  = ["arn:aws:ses:us-west-1:111122223333:identity/mail.example.com", "arn:aws:ses:us-west-1:111122223333:identity/*@*"]
      Condition = { StringEquals = { "ses:FromAddress" = "sign-in@mail.example.com" } }
    }))
    error_message = "Only single addresses, and only from the one sender."
  }
}

run "any_recipient_identity_is_refused" {
  command = plan
  variables { recipient_identity_arns = ["arn:aws:ses:us-west-1:111122223333:identity/*"] }
  expect_failures = [var.recipient_identity_arns]
}

run "another_accounts_recipient_identity_is_refused" {
  command = plan
  variables { recipient_identity_arns = ["arn:aws:ses:us-west-1:444455556666:identity/inbox.example.com"] }
  expect_failures = [var.recipient_identity_arns]
}

run "any_configuration_set_is_refused" {
  command = plan
  variables { configuration_set_arn = "arn:aws:ses:us-west-1:111122223333:configuration-set/*" }
  expect_failures = [var.configuration_set_arn]
}

run "another_domains_address_is_refused" {
  command = plan
  variables {
    sender = { identity_arn = "arn:aws:ses:us-west-1:111122223333:identity/mail.example.com", from = "sign-in@example.com" }
  }
  expect_failures = [var.sender]
}

run "any_address_is_refused" {
  command = plan
  variables {
    sender = { identity_arn = "arn:aws:ses:us-west-1:111122223333:identity/mail.example.com", from = "*@mail.example.com" }
  }
  expect_failures = [var.sender]
}

run "another_accounts_domain_is_refused" {
  command = plan
  variables {
    sender = { identity_arn = "arn:aws:ses:us-west-1:444455556666:identity/mail.example.com", from = "sign-in@mail.example.com" }
  }
  expect_failures = [var.sender]
}

run "a_wildcard_subject_is_refused" {
  command = plan
  variables {
    federation = {
      oidc_provider_arn = "arn:aws:iam::111122223333:oidc-provider/identity.example.com/aws-federation"
      audience          = "sts.amazonaws.com"
      subject           = "example-*"
    }
  }
  expect_failures = [var.federation]
}

run "a_provider_in_another_account_is_refused" {
  command = plan
  variables {
    account_id = "444455556666"
    sender     = { identity_arn = "arn:aws:ses:us-west-1:444455556666:identity/mail.example.com", from = "sign-in@mail.example.com" }
    federation = {
      oidc_provider_arn = "arn:aws:iam::444455556666:oidc-provider/identity.example.com/aws-federation"
      audience          = "sts.amazonaws.com"
      subject           = "example-directory"
    }
  }
  expect_failures = [aws_iam_role.mail]
}

run "the_role_says_whose_it_is" {
  command = plan
  assert {
    condition     = aws_iam_role.mail.name == "family-stage-identity-mail" && aws_iam_role.mail.tags == tomap({ Name = "family-stage-identity-mail", App = "family" })
    error_message = "Family's role keeps its name and tags."
  }
}

run "costumes_staging_has_a_role_of_its_own" {
  command = plan
  variables {
    name = "costume-stage"
  }
  assert {
    condition     = aws_iam_role.mail.name == "costume-stage-identity-mail" && aws_iam_role.mail.tags == tomap({ Name = "costume-stage-identity-mail", App = "costume" })
    error_message = "Costume's role has its own name and tags."
  }
}

run "another_apps_name_is_refused" {
  command = plan
  variables {
    name = "costume-prod"
  }
  expect_failures = [var.name]
}
