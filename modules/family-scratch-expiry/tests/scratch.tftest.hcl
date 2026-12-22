mock_provider "aws" {
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::444455556666:role/example" }
  }
  mock_resource "aws_lambda_function" {
    defaults = { arn = "arn:aws:lambda:us-west-1:444455556666:function:example" }
  }
  mock_resource "aws_cloudwatch_event_rule" {
    defaults = { arn = "arn:aws:events:us-west-1:444455556666:rule/example" }
  }
}

variables {
  account_id      = "444455556666"
  regions         = ["us-west-1", "us-west-2"]
  production      = { us-west-1 = "family-prod" }
  alarm_topic_arn = "arn:aws:sns:us-west-1:444455556666:example-alerts"
}

run "it_may_delete_only_scratch_and_covers_every_region" {
  command = apply
  assert {
    condition = [for s in jsondecode(aws_iam_role_policy.this.policy).Statement : s if s.Action == "rds:DeleteDBInstance"] == jsondecode(jsonencode([{
      Effect = "Allow"
      Action = "rds:DeleteDBInstance"
      Resource = [
        "arn:aws:rds:us-west-1:444455556666:db:family-scratch-*",
        "arn:aws:rds:us-west-2:444455556666:db:family-scratch-*",
      ]
    }]))
    error_message = "IAM itself refuses the function any database that is not named as scratch."
  }
  assert {
    condition = (
      jsondecode(aws_lambda_function.this.environment[0].variables.REGIONS) == ["us-west-1", "us-west-2"] &&
      jsondecode(aws_lambda_function.this.environment[0].variables.PRODUCTION) == { us-west-1 = "family-prod" } &&
      keys(aws_cloudwatch_metric_alarm.left) == ["us-west-1", "us-west-2"] && keys(aws_cloudwatch_metric_alarm.ending) == ["us-west-1", "us-west-2"] && keys(aws_cloudwatch_metric_alarm.unwatched) == ["us-west-1", "us-west-2"] &&
      alltrue([for a in concat(values(aws_cloudwatch_metric_alarm.left), values(aws_cloudwatch_metric_alarm.ending), values(aws_cloudwatch_metric_alarm.unwatched), [aws_cloudwatch_metric_alarm.failing]) :
      a.alarm_actions == toset(["arn:aws:sns:us-west-1:444455556666:example-alerts"])])
    )
    error_message = "Each Region is looked at and has an alarm that goes somewhere."
  }
}

run "it_needs_somebody_to_tell" {
  command = plan
  variables { alarm_topic_arn = null }
  expect_failures = [var.alarm_topic_arn]
}
